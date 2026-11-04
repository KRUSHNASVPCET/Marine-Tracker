"""Full drift forecast — the 72-hour trajectory system.

Combines forward advection (mean path + uncertainty cone), landfall PROBABILITY
from the ensemble spread, coast ETA, and an optional BACK-TRACK (where the parcel
likely drifted FROM — source attribution). Uses REAL Open-Meteo currents+winds
when live, else the synthetic field. Gridded CMEMS/ERA5 forcing is attempted
first when configured, falling back to point forcing.
"""
from __future__ import annotations

from config import settings

from . import data_interpolator, gridded_forcing
from .back_tracker import back_track
from .ensemble_model import DEFAULT_WINDAGE, mean_and_cone
from .eta_calculator import coast_eta_hours
from .lagrangian_model import integrate_members
from .landfall import landfall_stats
from .path_clamp import clamp_path_to_coast


def _camel_cone(cone: list[dict]) -> list[dict]:
    """mean_and_cone emits snake_case cone keys, but the API contract (and the
    Pydantic-aliased pipeline cone) is camelCase. Convert at the forecast
    boundary so consumers get one consistent shape — the Areas-page cone reads
    latMin/lonMin and silently rendered nothing while this leaked snake_case."""
    return [
        {"t": c["t"], "latMin": c["lat_min"], "latMax": c["lat_max"],
         "lonMin": c["lon_min"], "lonMax": c["lon_max"]}
        for c in cone
    ]


def _forcing(lat: float, lon: float, horizon: int) -> tuple[object | None, str]:
    """Best available forcing + a source label. gridded → point → synthetic."""
    if settings.demo_mode:
        return None, "demo"
    try:
        # bbox around the release point sized to bound a multi-day drift
        # (~3 km/h ≈ 0.03°/h); fetch_gridded_forcing adds its own margin.
        m = max(0.5, horizon * 0.03)
        box = {"north": lat + m, "south": lat - m, "east": lon + m, "west": lon - m}
        return gridded_forcing.fetch_gridded_forcing(box, horizon), "cmems"
    except Exception:  # noqa: BLE001 — gridded not available/failed → point forcing
        pass
    try:
        return data_interpolator.fetch_forcing(lat, lon, horizon), "open-meteo"
    except Exception:  # noqa: BLE001
        return None, "synthetic"

def forecast(lat: float, lon: float, horizon_hours: int = 72,
             coast_lon: float | None = None, include_backtrack: bool = True) -> dict:
    """Forward + backward trajectory, cone, landfall probability, coast ETA."""
    forcing, source = _forcing(lat, lon, horizon_hours)
    members = integrate_members(lat, lon, horizon_hours, DEFAULT_WINDAGE, forcing, direction=1)
    points, cone = mean_and_cone(members)

    eta = coast_eta_hours(points, coast_lon)
    landfall = landfall_stats(members, coast_lon)
    points, cone, end_hours, end_reason = clamp_path_to_coast(points, cone, coast_lon)

    out: dict = {
        "points": points, "cone": _camel_cone(cone),
        "etaHours": eta,
        "landfall": landfall,
        "windageCoeffs": list(DEFAULT_WINDAGE),
        "horizonHours": horizon_hours,
        "pathEndHours": end_hours,
        "pathEndReason": end_reason,
        "coastLon": coast_lon,
        "coastModel": "meridian",
        "dataSource": source,
    }
    if include_backtrack:
        b_points, b_cone = back_track(lat, lon, horizon_hours, DEFAULT_WINDAGE, forcing)
        out["backtrack"] = {"points": b_points, "cone": _camel_cone(b_cone)}
    return out


def forecast_multi(detections: list[dict], horizon_hours: int = 72,
                   coast_lon: float | None = None) -> list[dict]:
    """Run back-track for EACH plastic detection point separately.
    Returns list of {lat, lon, backtrack} — one per detection."""
    results = []
    for det in detections:
        lat, lon = det.get("lat"), det.get("lon")
        if lat is None or lon is None:
            continue
        forcing, _ = _forcing(lat, lon, horizon_hours)
        b_points, b_cone = back_track(lat, lon, horizon_hours, DEFAULT_WINDAGE, forcing)
        results.append({
            "lat": lat,
            "lon": lon,
            "backtrack": {"points": b_points, "cone": _camel_cone(b_cone)},
        })
    return results