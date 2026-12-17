"""Keyless real Sentinel-2 ingest from AWS Open Data (Element84 Earth Search).

Used when SATELLITE_PROVIDER=aws-stac. Returns the same (H, W, 6) float32 array as
the Sentinel Hub path in band_loader: five L2A reflectance bands (B04, B06, B08,
B8A, B11) plus SCL, on a regular lat/lon grid over the requested bbox.

How it works:
  1. STAC search for L2A scenes over the bbox, clearest first.
  2. For each scene, parse each band's Cloud-Optimised GeoTIFF header with tifffile
     over HTTP range requests, pick the overview level closest to the output
     resolution, and fetch only the tiles under the bbox.
  3. Project every output pixel centre to the scene's UTM zone (numpy) and sample
     the nearest source pixel.
  4. Mosaic: one scene per Sentinel-2 tile, largest overlap first; each later
     scene only fills pixels still missing or cloudy (like least-cloud mosaicking).

Pure Python + numpy + tifffile: no GDAL or other native libraries, so it runs on
any serverless image. No account or key is needed. Raises on failure; callers
fall back to synthetic pixels.
"""
from __future__ import annotations

import io
import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
import zlib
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

# One scene per Sentinel-2 tile (~110 km): enough tiles for a monitored region,
# while bounding the remote reads per scan.
_MAX_SCENES = 8

_HEADER_BYTES = 1 << 18  # first read: a COG keeps all IFDs + tile index up front
_TIMEOUT = 30
_TILE_WORKERS = 4

# Concurrent ingests per instance. Each one holds a few full-grid arrays plus the
# decoded tiles, so a burst of scans (e.g. Live mode in several tabs) queues here
# instead of exhausting the function's memory.
_MAX_INGESTS = 2
_INGEST_SLOTS = threading.BoundedSemaphore(_MAX_INGESTS)

_import_error: str | None = None


def available() -> bool:
    """True when the reader's dependencies import. Logs why not, once."""
    global _import_error
    try:
        import numpy  # noqa: F401, PLC0415
        import tifffile  # noqa: F401, PLC0415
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


# ── HTTP ──────────────────────────────────────────────────────────────────────
def _get_range(url: str, start: int, end: int, attempts: int = 3) -> tuple[bytes, int | None]:
    """Bytes [start, end] of url and the file's total size (from Content-Range).
    Retries dropped connections; HTTP errors are real answers and raise at once."""
    req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
    last: Exception | None = None
    for i in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:  # noqa: S310 — https
                body = resp.read()
                total = resp.headers.get("Content-Range", "").rpartition("/")[2]
                return body, int(total) if total.isdigit() else None
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, OSError) as exc:
            last = exc
            if i < attempts - 1:
                time.sleep(0.5 * (i + 1))
    raise last if last else RuntimeError(f"range request failed: {url}")


class _RangeFile(io.RawIOBase):
    """Read-only, seekable view of a remote file for tifffile's header parsing.
    The first _HEADER_BYTES are fetched once; reads past them become range requests."""

    def __init__(self, url: str):
        super().__init__()
        self.url = url
        self._pos = 0
        self._head, total = _get_range(url, 0, _HEADER_BYTES - 1)
        self._size = total if total is not None else len(self._head)

    @property
    def name(self) -> str:
        return self.url.rsplit("/", 1)[-1]

    @property
    def mode(self) -> str:
        return "rb"

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._pos = offset
        elif whence == io.SEEK_CUR:
            self._pos += offset
        else:
            self._pos = self._size + offset
        return self._pos

    def readinto(self, buf) -> int:
        n = min(len(buf), max(0, self._size - self._pos))
        if n == 0:
            return 0
        start, end = self._pos, self._pos + n
        if end <= len(self._head):
            data = self._head[start:end]
        else:
            data, _ = _get_range(self.url, start, end - 1)
        buf[: len(data)] = data
        self._pos += len(data)
        return len(data)


# ── STAC ──────────────────────────────────────────────────────────────────────
def _stac_url() -> str:
    return os.getenv("AWS_STAC_URL", DEFAULT_STAC_URL).rstrip("/") + "/search"


def search_items(bbox: dict, days_back: int, max_cloud: int, limit: int = 100) -> list[dict]:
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


def _epsg(item: dict, asset: dict) -> int | None:
    for src in (asset, item.get("properties", {})):
        if src.get("proj:epsg"):
            return int(src["proj:epsg"])
        code = str(src.get("proj:code") or "")
        if code.upper().startswith("EPSG:") and code[5:].isdigit():
            return int(code[5:])
    return None


def _scale_offset(asset: dict) -> tuple[float, float]:
    """DN → reflectance factors from the asset's raster:bands metadata."""
    bands = asset.get("raster:bands") or [{}]
    return float(bands[0].get("scale", 0.0001)), float(bands[0].get("offset", 0.0))


# ── Geometry ──────────────────────────────────────────────────────────────────
def _utm(lat, lon, epsg: int):
    """WGS84 lat/lon (degrees, numpy arrays) → UTM easting/northing for EPSG 326xx/327xx.
    Krüger series to third order in n: sub-millimetre within a zone."""
    import numpy as np  # noqa: PLC0415

    if 32601 <= epsg <= 32660:
        zone, false_northing = epsg - 32600, 0.0
    elif 32701 <= epsg <= 32760:
        zone, false_northing = epsg - 32700, 10_000_000.0
    else:
        raise RuntimeError(f"unsupported scene CRS EPSG:{epsg}")

    semi_major = 6_378_137.0
    flat = 1 / 298.257223563
    n = flat / (2 - flat)
    rect = semi_major / (1 + n) * (1 + n**2 / 4 + n**4 / 64)
    alphas = (n / 2 - 2 * n**2 / 3 + 5 * n**3 / 16, 13 * n**2 / 48 - 3 * n**3 / 5,
              61 * n**3 / 240)
    k0 = 0.9996
    c = 2 * math.sqrt(n) / (1 + n)

    phi = np.radians(lat)
    lam = np.radians(lon) - math.radians((zone - 1) * 6 - 180 + 3)
    sin_phi = np.sin(phi)
    t = np.sinh(np.arctanh(sin_phi) - c * np.arctanh(c * sin_phi))
    xi = np.arctan2(t, np.cos(lam))
    eta = np.arctanh(np.sin(lam) / np.sqrt(1 + t * t))
    east, north = eta.copy(), xi.copy()
    for j, alpha in enumerate(alphas, start=1):
        east += alpha * np.cos(2 * j * xi) * np.sinh(2 * j * eta)
        north += alpha * np.sin(2 * j * xi) * np.cosh(2 * j * eta)
    return 500_000.0 + k0 * rect * east, false_northing + k0 * rect * north


def _grid_lat_lon(bbox: dict, width: int, height: int):
    """Pixel-centre lat/lon of the output grid, flattened row-major (north → south)."""
    import numpy as np  # noqa: PLC0415

    lats = bbox["north"] - (np.arange(height) + 0.5) / height * (bbox["north"] - bbox["south"])
    lons = bbox["west"] + (np.arange(width) + 0.5) / width * (bbox["east"] - bbox["west"])
    lon2, lat2 = np.meshgrid(lons, lats)
    return lat2.ravel(), lon2.ravel()


# ── COG reading ───────────────────────────────────────────────────────────────
def _geotransform(asset: dict, page0) -> tuple[float, float, float, float]:
    """(x_origin, pixel_w, y_origin, pixel_h) of full-resolution level 0."""
    t = asset.get("proj:transform")
    if t and len(t) >= 6:
        return float(t[2]), float(t[0]), float(t[5]), abs(float(t[4]))
    scale = page0.tags["ModelPixelScaleTag"].value
    tie = page0.tags["ModelTiepointTag"].value
    return float(tie[3]), float(scale[0]), float(tie[4]), float(scale[1])


def _decode_tile(raw: bytes, page, index: int, byteorder: str):
    """One TIFF tile → (tilelength, tilewidth) array. Handles none/deflate with
    the horizontal predictor directly; anything else goes through tifffile."""
    import numpy as np  # noqa: PLC0415

    tl, tw = page.tilelength, page.tilewidth
    comp = int(page.compression)
    if comp == 1:
        buf = raw
    elif comp in (8, 32946):  # Adobe / legacy deflate
        buf = zlib.decompress(raw)
    else:
        data, _, _ = page.decode(raw, index, jpegtables=page.jpegtables)
        return np.asarray(data).reshape(tl, tw)
    native = np.dtype(page.dtype).newbyteorder("=")
    arr = np.frombuffer(buf, dtype=np.dtype(page.dtype).newbyteorder(byteorder),
                        count=tl * tw).reshape(tl, tw).astype(native)
    if int(page.predictor) == 2:  # horizontal differencing, wraps like the encoder
        arr = np.cumsum(arr, axis=1, dtype=native)
    return arr


def _sample_asset(href: str, asset: dict, east, north, grid_m: float):
    """Nearest-pixel sample of one COG at UTM points (east, north) → 1-D array with
    0 = no data, or None when the scene covers none of them."""
    import numpy as np  # noqa: PLC0415
    import tifffile  # noqa: PLC0415

    with tifffile.TiffFile(_RangeFile(href)) as tif:
        pages = [p for p in tif.pages if getattr(p, "tilewidth", 0)]
        if not pages:
            raise RuntimeError(f"not a tiled COG: {href}")
        page0 = pages[0]
        x0, sx, y0, sy = _geotransform(asset, page0)

        # Coarsest overview no coarser than ~1.5x the output grid: nearest sampling
        # from it is indistinguishable, and it needs far fewer tiles.
        level = page0
        for p in pages[1:]:
            factor = page0.imagewidth / p.imagewidth
            if sx * factor <= grid_m * 1.5 and p.imagewidth < level.imagewidth:
                level = p
        res_x = sx * page0.imagewidth / level.imagewidth
        res_y = sy * page0.imagelength / level.imagelength

        cols = np.floor((east - x0) / res_x)
        rows = np.floor((y0 - north) / res_y)
        idx = np.flatnonzero((cols >= 0) & (cols < level.imagewidth)
                             & (rows >= 0) & (rows < level.imagelength))
        if idx.size == 0:
            return None
        cols = cols[idx].astype(np.int32)
        rows = rows[idx].astype(np.int32)

        tl, tw = level.tilelength, level.tilewidth
        across = math.ceil(level.imagewidth / tw)
        tile_id = (rows // tl) * across + cols // tw
        needed = [int(t) for t in np.unique(tile_id)]
        offsets, counts = level.dataoffsets, level.databytecounts
        byteorder = tif.byteorder

        def fetch(t: int):
            if not counts[t]:
                return np.zeros((tl, tw), dtype=level.dtype)
            raw, _ = _get_range(href, offsets[t], offsets[t] + counts[t] - 1)
            return _decode_tile(raw, level, t, byteorder)

        out = np.zeros(east.shape, dtype=level.dtype)
        with ThreadPoolExecutor(max_workers=_TILE_WORKERS) as pool:
            for t, tile in zip(needed, pool.map(fetch, needed)):
                sel = tile_id == t
                out[idx[sel]] = tile[rows[sel] % tl, cols[sel] % tw]
        return out


def _read_scene(item: dict, east, north, grid_m: float):
    """All six channels of one scene at the given UTM points → (N, 6) float32 with
    reflectance + SCL, or None when the scene misses them."""
    import numpy as np  # noqa: PLC0415

    assets = item["assets"]

    def one(key: str):
        asset = assets[key]
        return _sample_asset(asset["href"], asset, east, north, grid_m)

    with ThreadPoolExecutor(max_workers=len(ASSETS)) as pool:
        layers = list(pool.map(one, ASSETS))
    if any(layer is None for layer in layers):
        return None

    out = np.zeros((east.size, len(ASSETS)), dtype="float32")
    for i, (key, layer) in enumerate(zip(ASSETS, layers)):
        if i == _SCL_INDEX:
            out[:, i] = layer
            continue
        scale, offset = _scale_offset(assets[key])
        # Clamp at 0 like Sentinel Hub's harmonised output (the -0.1 offset of
        # processing baseline 04.00+ can push very dark water slightly negative).
        refl = np.maximum(layer.astype("float32") * scale + offset, 0.0)
        out[:, i] = np.where(layer > 0, refl, 0.0)
    return out


def _tile_key(item: dict) -> str:
    """Sentinel-2 MGRS tile of a scene (e.g. '43QCA')."""
    props = item.get("properties", {})
    code = props.get("grid:code") or props.get("s2:mgrs_tile")
    if code:
        return str(code).removeprefix("MGRS-")
    parts = str(item.get("id", "")).split("_")
    return parts[1] if len(parts) > 1 else str(item.get("id"))


def _overlap(item: dict, bbox: dict) -> float:
    """Share of the bbox covered by the scene's bounding box (0-1)."""
    b = item.get("bbox") or []
    if len(b) < 4:
        return 0.0
    w = min(bbox["east"], b[2]) - max(bbox["west"], b[0])
    h = min(bbox["north"], b[3]) - max(bbox["south"], b[1])
    area = (bbox["east"] - bbox["west"]) * (bbox["north"] - bbox["south"])
    return max(0.0, w) * max(0.0, h) / area if area > 0 else 0.0


def _choose_scenes(items: list[dict], bbox: dict) -> list[dict]:
    """The clearest scene of each Sentinel-2 tile (items arrive clearest first),
    ordered by how much of the bbox the tile covers, at most _MAX_SCENES."""
    best: dict[str, dict] = {}
    for item in items:
        best.setdefault(_tile_key(item), item)
    ranked = sorted(best.values(), key=lambda it: _overlap(it, bbox), reverse=True)
    return [it for it in ranked if _overlap(it, bbox) > 0][:_MAX_SCENES]


def fetch_bands(bbox: dict, width: int, height: int, grid_m: float,
                days_back: int = 30, max_cloud: int = 50):
    """Least-cloud mosaic of real Sentinel-2 L2A over bbox → (H, W, 6) float32.

    One scene per Sentinel-2 tile, biggest overlap first; each later scene only
    fills pixels that are still missing or cloudy. At most _MAX_INGESTS run at once
    per instance, which keeps a burst of scans inside the function's memory."""
    import numpy as np  # noqa: PLC0415

    items = search_items(bbox, days_back, max_cloud)
    scenes = _choose_scenes(items, bbox)
    if not scenes:
        raise RuntimeError(f"no Sentinel-2 L2A scene under {max_cloud}% cloud "
                           f"in the last {days_back} days")

    with _INGEST_SLOTS:
        lat, lon = _grid_lat_lon(bbox, width, height)
        mosaic = np.zeros((lat.size, len(ASSETS)), dtype="float32")
        have = np.zeros(lat.size, dtype=bool)   # any valid pixel placed
        clear = np.zeros(lat.size, dtype=bool)  # a clear (usable) pixel placed
        used = 0
        for item in scenes:
            need = np.flatnonzero(~clear)
            if need.size == 0:
                break
            epsg = _epsg(item, item["assets"][ASSETS[0]])
            if epsg is None:
                log.info("skipping scene %s: no EPSG code", item.get("id"))
                continue
            east, north = _utm(lat[need], lon[need], epsg)
            scene = _read_scene(item, east, north, grid_m)
            if scene is None:
                continue
            scl = scene[:, _SCL_INDEX]
            valid = scl > 0
            good = valid & ~np.isin(scl, _SCL_BAD)
            take = (valid & ~have[need]) | (good & ~clear[need])
            mosaic[need[take]] = scene[take]
            have[need[valid]] = True
            clear[need[good]] = True
            used += 1
            log.info("earth-search %s (tile %s, cloud %s%%): %.0f%% of grid observed",
                     item.get("id"), _tile_key(item),
                     item.get("properties", {}).get("eo:cloud_cover"), 100.0 * have.mean())

    if not have.any():
        raise RuntimeError("Sentinel-2 scenes found but none cover this area")
    log.info("earth-search mosaic %sx%s px (~%.0f m/px) from %d scene(s), %.0f%% observed",
             width, height, grid_m, used, 100.0 * have.mean())
    return mosaic.reshape(height, width, len(ASSETS))
