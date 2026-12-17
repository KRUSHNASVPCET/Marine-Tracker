"""Keyless real Sentinel-2 ingest from AWS Open Data (Element84 Earth Search).

Used when SATELLITE_PROVIDER=aws-stac. Returns the same (H, W, 6) float32 array as
the Sentinel Hub path in band_loader: five L2A reflectance bands (B04, B06, B08,
B8A, B11) plus SCL, on a regular EPSG:4326 grid over the requested bbox.

How it works:
  1. STAC search for L2A scenes over the bbox, clearest first.
  2. For each scene, read only the window covering the bbox from its Cloud-Optimised
     GeoTIFFs (HTTP range requests; overviews when the grid is coarser than 10-20 m)
     and reproject it onto the output grid.
  3. Mosaic: fill pixels that are still empty or cloudy from the next-clearest scene,
     the same idea as Sentinel Hub's least-cloud mosaicking.

No account or key is needed. Raises on failure; callers fall back to synthetic pixels.
"""
from __future__ import annotations

import json
import math
import os
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from logger import get_logger

log = get_logger("satellite.earth_search")

DEFAULT_STAC_URL = "https://earth-search.aws.element84.com/v1"

# Earth Search asset key for each output channel, in band_loader.BANDS order.
ASSETS = ("red", "rededge2", "nir", "nir08", "swir16", "scl")
_SCL_INDEX = 5

# SCL classes that are NOT usable surface: no data, saturated, cloud shadow,
# cloud medium/high probability, thin cirrus. Pixels in these classes are replaced
# by a clearer scene when one is available.
_SCL_BAD = (0, 1, 3, 8, 9, 10)

# Enough scenes to cover a region that spans several Sentinel-2 tiles, while
# bounding the number of remote reads per scan.
_MAX_SCENES = 6
_GOOD_ENOUGH = 0.98  # stop once this share of the grid has clear pixels

_GDAL_ENV = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif",
    "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
    "GDAL_HTTP_MULTIPLEX": "YES",
    "GDAL_HTTP_MAX_RETRY": "3",
    "GDAL_HTTP_RETRY_DELAY": "1",
    "VSI_CACHE": "TRUE",
}


_import_error: str | None = None


def available() -> bool:
    """True when the GDAL-backed reader can be imported. Logs why not, once."""
    global _import_error
    try:
        import numpy  # noqa: F401, PLC0415
        import rasterio  # noqa: F401, PLC0415
    except Exception as exc:  # noqa: BLE001 — ImportError or a native-library OSError
        reason = f"{type(exc).__name__}: {exc}"
        if reason != _import_error:
            log.warning("AWS Sentinel-2 reader unavailable: %s", reason)
        _import_error = reason
        return False
    _import_error = None
    return True


def import_error() -> str | None:
    """Why the reader could not be imported on the last check, if it could not."""
    return _import_error


def _stac_url() -> str:
    return os.getenv("AWS_STAC_URL", DEFAULT_STAC_URL).rstrip("/") + "/search"


def search_items(bbox: dict, days_back: int, max_cloud: int, limit: int = 20) -> list[dict]:
    """L2A STAC items over the bbox within days_back, under max_cloud %, clearest first."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days_back)
    body = {
        "collections": ["sentinel-2-l2a"],
        "bbox": [bbox["west"], bbox["south"], bbox["east"], bbox["north"]],
        "datetime": f"{start.strftime('%Y-%m-%dT%H:%M:%SZ')}/{end.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "query": {"eo:cloud_cover": {"lt": max_cloud}},
        "sortby": [{"field": "properties.eo:cloud_cover", "direction": "asc"}],
        "limit": limit,
    }
    req = urllib.request.Request(
        _stac_url(), data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/geo+json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 — fixed https URL
        features = json.loads(resp.read().decode()).get("features", [])
    return [f for f in features if all(k in f.get("assets", {}) for k in ASSETS)]


def _scale_offset(asset: dict) -> tuple[float, float]:
    """DN → reflectance factors from the asset's raster:bands metadata."""
    bands = asset.get("raster:bands") or [{}]
    return float(bands[0].get("scale", 0.0001)), float(bands[0].get("offset", 0.0))


def _read_onto_grid(href: str, bbox: dict, dst_transform, width: int, height: int,
                    grid_m: float, categorical: bool):
    """Read the bbox window of one COG and reproject it onto the output grid.
    Returns a (height, width) array with 0 = no data, or None if the scene misses the bbox."""
    import numpy as np  # noqa: PLC0415
    import rasterio  # noqa: PLC0415
    from rasterio.enums import Resampling  # noqa: PLC0415
    from rasterio.transform import Affine  # noqa: PLC0415
    from rasterio.warp import reproject, transform_bounds  # noqa: PLC0415
    from rasterio.windows import Window, from_bounds  # noqa: PLC0415

    with rasterio.Env(**_GDAL_ENV), rasterio.open(href) as src:
        left, bottom, right, top = transform_bounds(
            "EPSG:4326", src.crs, bbox["west"], bbox["south"], bbox["east"], bbox["north"],
            densify_pts=21,
        )
        win = from_bounds(left, bottom, right, top, transform=src.transform)
        col0 = max(0, math.floor(win.col_off))
        row0 = max(0, math.floor(win.row_off))
        col1 = min(src.width, math.ceil(win.col_off + win.width))
        row1 = min(src.height, math.ceil(win.row_off + win.height))
        if col1 <= col0 or row1 <= row0:
            return None
        win = Window(col0, row0, col1 - col0, row1 - row0)

        # Read no finer than the output grid needs (GDAL uses the COG overviews).
        factor = max(1.0, grid_m / abs(src.res[0]))
        out_w = max(1, math.ceil(win.width / factor))
        out_h = max(1, math.ceil(win.height / factor))
        data = src.read(
            1, window=win, out_shape=(out_h, out_w),
            resampling=Resampling.nearest if categorical else Resampling.average,
        )
        src_transform = src.window_transform(win) * Affine.scale(win.width / out_w,
                                                                 win.height / out_h)
        dst = np.zeros((height, width), dtype=data.dtype)
        reproject(
            source=data, destination=dst,
            src_transform=src_transform, src_crs=src.crs, src_nodata=0,
            dst_transform=dst_transform, dst_crs="EPSG:4326", dst_nodata=0,
            resampling=Resampling.nearest if categorical else Resampling.bilinear,
        )
        return dst


def _read_scene(item: dict, bbox: dict, dst_transform, width: int, height: int, grid_m: float):
    """All six channels of one scene on the output grid → (H, W, 6) float32, or None."""
    import numpy as np  # noqa: PLC0415

    assets = item["assets"]

    def one(i: int):
        return _read_onto_grid(assets[ASSETS[i]]["href"], bbox, dst_transform, width, height,
                               grid_m, categorical=(i == _SCL_INDEX))

    with ThreadPoolExecutor(max_workers=len(ASSETS)) as pool:
        layers = list(pool.map(one, range(len(ASSETS))))
    if any(layer is None for layer in layers):
        return None

    out = np.zeros((height, width, len(ASSETS)), dtype="float32")
    for i, layer in enumerate(layers):
        if i == _SCL_INDEX:
            out[:, :, i] = layer
            continue
        scale, offset = _scale_offset(assets[ASSETS[i]])
        # Clamp at 0 like Sentinel Hub's harmonised output (the -0.1 offset of
        # processing baseline 04.00+ can push very dark water slightly negative).
        refl = np.maximum(layer.astype("float32") * scale + offset, 0.0)
        out[:, :, i] = np.where(layer > 0, refl, 0.0)
    return out


def fetch_bands(bbox: dict, width: int, height: int, grid_m: float,
                days_back: int = 30, max_cloud: int = 50):
    """Least-cloud mosaic of real Sentinel-2 L2A over bbox → (H, W, 6) float32."""
    import numpy as np  # noqa: PLC0415
    from rasterio.transform import from_bounds  # noqa: PLC0415

    items = search_items(bbox, days_back, max_cloud)
    if not items:
        raise RuntimeError(f"no Sentinel-2 L2A scene under {max_cloud}% cloud "
                           f"in the last {days_back} days")

    dst_transform = from_bounds(bbox["west"], bbox["south"], bbox["east"], bbox["north"],
                                width, height)
    mosaic = np.zeros((height, width, len(ASSETS)), dtype="float32")
    have = np.zeros((height, width), dtype=bool)   # any valid pixel placed
    clear = np.zeros((height, width), dtype=bool)  # a clear (usable) pixel placed
    used = 0
    for item in items[:_MAX_SCENES]:
        scene = _read_scene(item, bbox, dst_transform, width, height, grid_m)
        if scene is None:
            continue
        scl = scene[:, :, _SCL_INDEX]
        valid = scl > 0
        good = valid & ~np.isin(scl, _SCL_BAD)
        take = (valid & ~have) | (good & ~clear)
        mosaic[take] = scene[take]
        have |= valid
        clear |= good
        used += 1
        log.info("earth-search scene %s (cloud %s%%): %.0f%% clear so far",
                 item.get("id"), item.get("properties", {}).get("eo:cloud_cover"),
                 100.0 * clear.mean())
        if clear.mean() >= _GOOD_ENOUGH:
            break

    if not have.any():
        raise RuntimeError("Sentinel-2 scenes found but none cover this area")
    log.info("earth-search mosaic %sx%s px (~%s m/px) from %d scene(s)",
             width, height, grid_m, used)
    return mosaic
