"""Source-only Earth-observation ingestion for DCEFI study locations.

This module never substitutes synthetic values. Each extractor either returns a
source-backed observation with its provenance or raises ``SourceDataUnavailable``.
"""

from __future__ import annotations

import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

LANDSAT_COLLECTIONS = (
    "LANDSAT/LC08/C02/T1_L2",
    "LANDSAT/LC09/C02/T1_L2",
)
LANDSAT_SOURCE_URL = "https://doi.org/10.5066/P9OGBGM6"
SENTINEL_COLLECTION = "COPERNICUS/S2_SR_HARMONIZED"
SENTINEL_SOURCE_URL = "https://documentation.dataspace.copernicus.eu/Data/SentinelMissions/Sentinel2.html"
ERA5_COLLECTION = "ECMWF/ERA5_LAND/HOURLY"
ERA5_SOURCE_URL = "https://doi.org/10.24381/cds.e2161bac"
MODIS_TERRA_COLLECTION = "MODIS/061/MOD11A1"
MODIS_AQUA_COLLECTION = "MODIS/061/MYD11A1"
VIIRS_DAY_COLLECTION = "NASA/VIIRS/002/VNP21A1D"
VIIRS_NIGHT_COLLECTION = "NASA/VIIRS/002/VNP21A1N"
WORLDCOVER_COLLECTION = "ESA/WorldCover/v200"
JRC_GSW_IMAGE = "JRC/GSW1_4/GlobalSurfaceWater"
COP_DEM_COLLECTION = "COPERNICUS/DEM/GLO30_2024_1"
LCZ_COLLECTION = "RUB/RUBCLIM/LCZ/global_lcz_map/latest"
WORLDPOP_COLLECTION = "WorldPop/GP/100m/R2025A/v1/pop"
OPEN_BUILDINGS_COLLECTION = "GOOGLE/Research/open-buildings/v3/polygons"

_GEE_INITIALIZED = False


class SourceDataUnavailable(RuntimeError):
    """Raised when a requested source cannot provide usable observations."""


def init_gee(project_id: str | None = None) -> bool:
    """Initialise Earth Engine and return whether authenticated access is available.

    The function intentionally does not enable a fallback mode. Callers must
    stop processing when this returns ``False``.
    """
    global _GEE_INITIALIZED
    if _GEE_INITIALIZED:
        return True

    project = project_id or os.getenv("EE_PROJECT_ID") or os.getenv("EARTHENGINE_PROJECT")
    try:
        import ee

        ee.Initialize(project=project) if project else ee.Initialize()
        _GEE_INITIALIZED = True
        logger.info("Google Earth Engine initialized successfully.")
        return True
    except Exception as exc:
        _GEE_INITIALIZED = False
        logger.error("Google Earth Engine is unavailable: %s", exc)
        return False


def is_gee_available() -> bool:
    return _GEE_INITIALIZED


def _require_gee() -> Any:
    if not is_gee_available():
        raise SourceDataUnavailable(
            "Google Earth Engine is not initialized. Authenticate first; no result was created."
        )
    import ee

    return ee


def _rounded(value: Any, places: int) -> float | None:
    return round(float(value), places) if value is not None else None


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _local_utm_crs(latitude: float, longitude: float) -> str:
    """Return local WGS84 UTM EPSG code to preserve equal pixel area across latitudes."""
    zone = int((longitude + 180.0) // 6.0) + 1
    epsg_prefix = 326 if latitude >= 0.0 else 327
    return f"EPSG:{epsg_prefix}{zone:02d}"


def _exclusive_end_date(end_date: str) -> str:
    """Convert inclusive YYYY-MM-DD date string to GEE exclusive end date (+1 day)."""
    dt = datetime.strptime(end_date, "%Y-%m-%d").date() + timedelta(days=1)
    return dt.isoformat()


def _imd_season(month: int) -> str:
    """Classify month into India Meteorological Department (IMD) climatological season."""
    if month in (12, 1, 2):
        return "Winter_DJF"
    if month in (3, 4, 5):
        return "PreMonsoon_MAM"
    if month in (6, 7, 8, 9):
        return "Monsoon_JJAS"
    return "PostMonsoon_ON"


def _compute_vpd_kpa(temp_c: float | None, dewpoint_c: float | None) -> float | None:
    """Tetens saturation vapor pressure deficit in kPa from air and dewpoint temp (°C)."""
    if temp_c is None or dewpoint_c is None:
        return None
    es = 0.61078 * math.exp((17.27 * temp_c) / (temp_c + 237.3))
    ea = 0.61078 * math.exp((17.27 * dewpoint_c) / (dewpoint_c + 237.3))
    return max(0.0, es - ea)


def _gee_get_info(ee_obj: Any, retries: int = 4, base_delay: float = 2.0, context: str = "GEE RPC") -> Any:
    """Execute `.getInfo()` with exponential backoff; fail closed on exhaustion."""
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            return ee_obj.getInfo()
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries:
                sleep_s = base_delay * (2 ** attempt)
                logger.warning("%s transient failure (attempt %s/%s): %s; retrying in %.1fs", context, attempt + 1, retries, exc, sleep_s)
                time.sleep(sleep_s)
    raise SourceDataUnavailable(f"{context} failed after {retries} attempts: {last_exc}")


def _observation_manifest(collection: Any, product_property: str) -> list[dict[str, str | None]]:
    """Return product identifiers and acquisition times for a collection."""
    ordered = collection.sort("system:time_start")
    identifiers = _gee_get_info(ordered.aggregate_array(product_property), context="manifest_ids")
    indices = _gee_get_info(ordered.aggregate_array("system:index"), context="manifest_idx")
    timestamps = _gee_get_info(ordered.aggregate_array("system:time_start"), context="manifest_ts")
    manifest: list[dict[str, str | None]] = []
    for product_id, index, timestamp in zip(identifiers, indices, timestamps):
        acquired_at = None
        if timestamp is not None:
            acquired_at = datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        manifest.append(
            {
                "product_id": product_id,
                "earth_engine_index": index,
                "acquired_at_utc": acquired_at,
            }
        )
    return manifest


def _study_geometries(
    latitude: float,
    longitude: float,
    core_radius_m: float,
    baseline_inner_m: float,
    baseline_outer_m: float,
) -> tuple[Any, Any]:
    ee = _require_gee()
    point = ee.Geometry.Point([longitude, latitude])
    core = point.buffer(core_radius_m)
    baseline = point.buffer(baseline_outer_m).difference(point.buffer(baseline_inner_m))
    return core, baseline


def _static_masks(core_geom: Any, baseline_geom: Any, utm_crs: str) -> dict[str, Any]:
    """Build water, elevation (±30 m of core median), and ESA WorldCover built-up masks."""
    ee = _require_gee()
    worldcover = ee.ImageCollection(WORLDCOVER_COLLECTION).first().select("Map")
    jrc_occ = ee.Image(JRC_GSW_IMAGE).select("occurrence").unmask(0)
    non_water = jrc_occ.lt(10).And(worldcover.neq(80))

    dem = ee.ImageCollection(COP_DEM_COLLECTION).filterBounds(baseline_geom).mosaic().select("DEM")
    core_elev_dict = _gee_get_info(
        dem.updateMask(non_water).reduceRegion(
            reducer=ee.Reducer.median(),
            geometry=core_geom,
            scale=30,
            crs=utm_crs,
            maxPixels=1e8,
        ),
        context="core_dem_median",
    )
    core_elev_m = core_elev_dict.get("DEM")
    if core_elev_m is None:
        # Try DEM without water mask fallback only if core DEM is valid land
        raw_elev_dict = _gee_get_info(
            dem.reduceRegion(
                reducer=ee.Reducer.median(),
                geometry=core_geom,
                scale=30,
                crs=utm_crs,
                maxPixels=1e8,
            ),
            context="core_dem_raw",
        )
        core_elev_m = raw_elev_dict.get("DEM")
    if core_elev_m is None:
        raise SourceDataUnavailable("Copernicus DEM returned no elevation inside core zone.")

    elev_match = dem.subtract(float(core_elev_m)).abs().lte(30.0)
    base_all_land_mask = non_water.And(elev_match)
    base_lulc_built_mask = base_all_land_mask.And(worldcover.eq(50))

    return {
        "non_water": non_water,
        "base_all_land_mask": base_all_land_mask,
        "base_lulc_built_mask": base_lulc_built_mask,
        "worldcover": worldcover,
        "dem": dem,
        "core_elev_m": float(core_elev_m),
    }


def _zone_capacity_pixels(mask_img: Any, geom: Any, scale: int, crs: str) -> int:
    ee = _require_gee()
    res = _gee_get_info(
        mask_img.selfMask().rename("m").reduceRegion(
            reducer=ee.Reducer.count(),
            geometry=geom,
            scale=scale,
            crs=crs,
            maxPixels=1e8,
        ),
        context="zone_capacity_pixels",
    )
    return int(res.get("m") or 0)


def extract_landsat_scene_panel(
    latitude: float,
    longitude: float,
    start_date: str,
    end_date: str,
    core_radius_m: float = 250.0,
    baseline_inner_m: float = 1500.0,
    baseline_outer_m: float = 4000.0,
    scale: int = 30,
    min_core_coverage: float = 0.70,
    min_base_coverage: float = 0.50,
    include_era5_match: bool = True,
) -> list[dict[str, Any]]:
    """Extract per-scene QA-screened Landsat 8/9 LST + optical + ERA5 matched panel.

    Fixes:
    - Exclusive end date (+1 day) so Dec 31 is never silently truncated.
    - Explicit local UTM CRS (`EPSG:326xx`) to eliminate latitude pixel-area distortion.
    - Masks QA_PIXEL bit 7 (water) + JRC GSW + WorldCover water + ±30 m DEM topography.
    - Enforces >=70% core and >=50% baseline valid-pixel coverage gates (no 1-pixel loophole).
    - Computes both all-land baseline and ESA WorldCover built-up LULC-matched baseline.
    - Quantifies dynamic NDVI-emissivity vs. ASTER-GED ST_EMIS sensitivity.
    - Matches ERA5-Land hourly T2m, Td2m, solar radiation, and 10m wind to scene overpass time.
    """
    ee = _require_gee()
    utm_crs = _local_utm_crs(latitude, longitude)
    core, baseline = _study_geometries(
        latitude, longitude, core_radius_m, baseline_inner_m, baseline_outer_m
    )
    masks = _static_masks(core, baseline, utm_crs)
    non_water = masks["non_water"]
    base_all_mask = masks["base_all_land_mask"]
    base_lulc_mask = masks["base_lulc_built_mask"]

    core_capacity = max(1, _zone_capacity_pixels(non_water, core, scale, utm_crs))
    base_capacity = max(1, _zone_capacity_pixels(base_all_mask, baseline, scale, utm_crs))
    min_core_px = max(1, int(math.ceil(min_core_coverage * core_capacity)))
    min_base_px = max(1, int(math.ceil(min_base_coverage * base_capacity)))

    point = ee.Geometry.Point([longitude, latitude])
    era5_sample_geom = point.buffer(12000)

    end_exclusive = _exclusive_end_date(end_date)
    raw_collection = (
        ee.ImageCollection(LANDSAT_COLLECTIONS[0])
        .merge(ee.ImageCollection(LANDSAT_COLLECTIONS[1]))
        .filterBounds(baseline)
        .filterDate(start_date, end_exclusive)
    )

    era5_coll = ee.ImageCollection(ERA5_COLLECTION).select(
        [
            "temperature_2m",
            "dewpoint_temperature_2m",
            "surface_solar_radiation_downwards_hourly",
            "u_component_of_wind_10m",
            "v_component_of_wind_10m",
        ]
    )

    def per_scene_feature(image: Any) -> Any:
        qa = image.select("QA_PIXEL")
        # Exclude fill(0), dilated cloud(1), cirrus(2), cloud(3), shadow(4), snow(5), water(7)
        qa_clear = (
            qa.bitwiseAnd(1).eq(0)
            .And(qa.bitwiseAnd(1 << 1).eq(0))
            .And(qa.bitwiseAnd(1 << 2).eq(0))
            .And(qa.bitwiseAnd(1 << 3).eq(0))
            .And(qa.bitwiseAnd(1 << 4).eq(0))
            .And(qa.bitwiseAnd(1 << 5).eq(0))
            .And(qa.bitwiseAnd(1 << 7).eq(0))
        )

        lst_k = image.select("ST_B10").multiply(0.00341802).add(149.0)
        lst_c = lst_k.subtract(273.15).rename("lst_c")
        st_qa_k = image.select("ST_QA").multiply(0.01).rename("st_qa_k")
        st_emis = image.select("ST_EMIS").multiply(0.0001).rename("st_emis")

        sr = (
            image.select(["SR_B2", "SR_B4", "SR_B5", "SR_B6", "SR_B7"])
            .multiply(0.0000275)
            .add(-0.2)
            .clamp(0.0, 1.0)
        )
        ndvi = sr.normalizedDifference(["SR_B5", "SR_B4"]).rename("ndvi")
        ndbi = sr.normalizedDifference(["SR_B6", "SR_B5"]).rename("ndbi")
        ndmi_swir2 = sr.normalizedDifference(["SR_B5", "SR_B7"]).rename("ndmi_swir2")
        albedo = (
            sr.select("SR_B2").multiply(0.356)
            .add(sr.select("SR_B4").multiply(0.130))
            .add(sr.select("SR_B5").multiply(0.373))
            .add(sr.select("SR_B6").multiply(0.085))
            .add(sr.select("SR_B7").multiply(0.072))
            .subtract(0.0018)
            .rename("albedo")
        )

        # Dynamic NDVI emissivity (Sobrino et al., 2004) & Planck 10.9 um sensitivity
        pv = ndvi.subtract(0.2).divide(0.3).clamp(0.0, 1.0).pow(2)
        emis_mixed = pv.multiply(0.004).add(0.986)
        emis_soil = sr.select("SR_B4").multiply(-0.035).add(0.979).clamp(0.94, 0.99)
        emis_dyn = (
            emis_mixed
            .where(ndvi.lt(0.2), emis_soil)
            .where(ndvi.gt(0.5), 0.990)
            .rename("emis_dyn")
        )
        # First-order radiative sensitivity: dT = -(lambda_um * T^2 / (c2 * eps)) * d_eps
        # lambda = 10.9e-6 m, c2 = 0.014388 m K
        dt_emis_sens = (
            lst_k.pow(2)
            .multiply(10.9e-6 / 0.014388)
            .divide(st_emis.max(0.90))
            .multiply(emis_dyn.subtract(st_emis))
            .multiply(-1.0)
            .rename("dt_emis_sens")
        )

        phys_valid = qa_clear.And(lst_c.gt(-10.0)).And(lst_c.lt(85.0))
        core_img = ee.Image.cat([lst_c, st_qa_k, st_emis, emis_dyn, dt_emis_sens, ndvi, ndbi, ndmi_swir2, albedo]).updateMask(
            phys_valid.And(non_water)
        )
        base_all_img = ee.Image.cat([lst_c, st_emis, dt_emis_sens, ndvi, ndbi, ndmi_swir2, albedo]).updateMask(
            phys_valid.And(base_all_mask)
        )
        base_lulc_img = lst_c.updateMask(phys_valid.And(base_lulc_mask))

        core_reducer = ee.Reducer.mean().combine(ee.Reducer.count(), "", True)
        core_stats = core_img.reduceRegion(
            reducer=core_reducer, geometry=core, scale=scale, crs=utm_crs, maxPixels=1e8
        )
        base_stats = base_all_img.reduceRegion(
            reducer=core_reducer, geometry=baseline, scale=scale, crs=utm_crs, maxPixels=1e8
        )
        lulc_stats = base_lulc_img.reduceRegion(
            reducer=core_reducer, geometry=baseline, scale=scale, crs=utm_crs, maxPixels=1e8
        )

        props = {
            "product_id": image.get("LANDSAT_PRODUCT_ID"),
            "spacecraft": image.get("SPACECRAFT_ID"),
            "time_start": image.get("system:time_start"),
            "core_lst_c": core_stats.get("lst_c_mean"),
            "core_n": core_stats.get("lst_c_count"),
            "core_st_qa_k": core_stats.get("st_qa_k_mean"),
            "core_st_emis": core_stats.get("st_emis_mean"),
            "core_emis_dyn": core_stats.get("emis_dyn_mean"),
            "core_dt_emis_sens": core_stats.get("dt_emis_sens_mean"),
            "core_ndvi": core_stats.get("ndvi_mean"),
            "core_ndbi": core_stats.get("ndbi_mean"),
            "core_ndmi_swir2": core_stats.get("ndmi_swir2_mean"),
            "core_albedo": core_stats.get("albedo_mean"),
            "base_lst_c": base_stats.get("lst_c_mean"),
            "base_n": base_stats.get("lst_c_count"),
            "base_st_emis": base_stats.get("st_emis_mean"),
            "base_dt_emis_sens": base_stats.get("dt_emis_sens_mean"),
            "base_ndvi": base_stats.get("ndvi_mean"),
            "base_ndbi": base_stats.get("ndbi_mean"),
            "base_ndmi_swir2": base_stats.get("ndmi_swir2_mean"),
            "base_albedo": base_stats.get("albedo_mean"),
            "base_lulc_lst_c": lulc_stats.get("lst_c_mean"),
            "base_lulc_n": lulc_stats.get("lst_c_count"),
        }

        if include_era5_match:
            t_ms = ee.Number(image.get("system:time_start"))
            t_win_start = ee.Date(t_ms.subtract(3600000))
            t_win_end = ee.Date(t_ms.add(3600000))
            era5_img = era5_coll.filterDate(t_win_start, t_win_end).mean()
            era5_stats = era5_img.reduceRegion(
                reducer=ee.Reducer.mean(), geometry=era5_sample_geom, scale=11132, maxPixels=1e6
            )
            props.update(
                {
                    "era5_t2m_k": era5_stats.get("temperature_2m"),
                    "era5_td2m_k": era5_stats.get("dewpoint_temperature_2m"),
                    "era5_solar_j_hr": era5_stats.get("surface_solar_radiation_downwards_hourly"),
                    "era5_u10": era5_stats.get("u_component_of_wind_10m"),
                    "era5_v10": era5_stats.get("v_component_of_wind_10m"),
                }
            )

        return ee.Feature(None, props)

    fc = (
        raw_collection.map(per_scene_feature)
        .filter(ee.Filter.gte("core_n", min_core_px))
        .filter(ee.Filter.gte("base_n", min_base_px))
        .filter(ee.Filter.notNull(["core_lst_c", "base_lst_c"]))
    )

    info = _gee_get_info(fc, context=f"landsat_scene_panel({latitude:.4f},{longitude:.4f},{start_date}:{end_date})")
    features = info.get("features", [])

    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for feat in features:
        p = feat.get("properties", {})
        pid = p.get("product_id")
        if pid and pid in seen_ids:
            continue
        if pid:
            seen_ids.add(pid)

        t_ms = p.get("time_start")
        if t_ms is None:
            continue
        dt_utc = datetime.fromtimestamp(t_ms / 1000.0, tz=timezone.utc)
        core_lst = p.get("core_lst_c")
        base_lst = p.get("base_lst_c")
        if core_lst is None or base_lst is None:
            continue

        base_lulc_lst = p.get("base_lulc_lst_c")
        base_lulc_n = int(p.get("base_lulc_n") or 0)
        delta_t_lulc = (
            float(core_lst) - float(base_lulc_lst)
            if (base_lulc_lst is not None and base_lulc_n >= 20)
            else None
        )

        era5_t2m_c = float(p["era5_t2m_k"]) - 273.15 if p.get("era5_t2m_k") is not None else None
        era5_td2m_c = float(p["era5_td2m_k"]) - 273.15 if p.get("era5_td2m_k") is not None else None
        era5_solar_wm2 = (
            float(p["era5_solar_j_hr"]) / 3600.0 if p.get("era5_solar_j_hr") is not None else None
        )
        u10 = float(p["era5_u10"]) if p.get("era5_u10") is not None else None
        v10 = float(p["era5_v10"]) if p.get("era5_v10") is not None else None
        wind_speed = math.hypot(u10, v10) if (u10 is not None and v10 is not None) else None
        wind_to_deg = (
            (math.degrees(math.atan2(u10, v10)) % 360.0)
            if (wind_speed is not None and wind_speed > 0.0)
            else None
        )

        core_emis_sens = p.get("core_dt_emis_sens")
        base_emis_sens = p.get("base_dt_emis_sens")
        delta_t_emis_shift = (
            float(core_emis_sens) - float(base_emis_sens)
            if (core_emis_sens is not None and base_emis_sens is not None)
            else None
        )

        def _diff(a: Any, b: Any) -> float | None:
            return float(a) - float(b) if (a is not None and b is not None) else None

        records.append(
            {
                "product_id": pid,
                "spacecraft": p.get("spacecraft"),
                "acquired_at_utc": dt_utc.isoformat().replace("+00:00", "Z"),
                "year": dt_utc.year,
                "month": dt_utc.month,
                "season": _imd_season(dt_utc.month),
                "utm_crs": utm_crs,
                "core_elev_m": round(masks["core_elev_m"], 1),
                "core_n": int(p.get("core_n") or 0),
                "core_capacity_px": core_capacity,
                "base_n": int(p.get("base_n") or 0),
                "base_capacity_px": base_capacity,
                "base_lulc_n": base_lulc_n,
                "core_lst_c": float(core_lst),
                "base_lst_c": float(base_lst),
                "delta_t_all": float(core_lst) - float(base_lst),
                "base_lulc_lst_c": float(base_lulc_lst) if delta_t_lulc is not None else None,
                "delta_t_lulc": delta_t_lulc,
                "core_st_qa_k": float(p["core_st_qa_k"]) if p.get("core_st_qa_k") is not None else None,
                "core_st_emis": float(p["core_st_emis"]) if p.get("core_st_emis") is not None else None,
                "core_emis_dyn": float(p["core_emis_dyn"]) if p.get("core_emis_dyn") is not None else None,
                "delta_t_emis_shift": delta_t_emis_shift,
                "core_ndvi": float(p["core_ndvi"]) if p.get("core_ndvi") is not None else None,
                "base_ndvi": float(p["base_ndvi"]) if p.get("base_ndvi") is not None else None,
                "delta_ndvi": _diff(p.get("core_ndvi"), p.get("base_ndvi")),
                "core_ndbi": float(p["core_ndbi"]) if p.get("core_ndbi") is not None else None,
                "base_ndbi": float(p["base_ndbi"]) if p.get("base_ndbi") is not None else None,
                "delta_ndbi": _diff(p.get("core_ndbi"), p.get("base_ndbi")),
                "core_ndmi_swir2": float(p["core_ndmi_swir2"]) if p.get("core_ndmi_swir2") is not None else None,
                "base_ndmi_swir2": float(p["base_ndmi_swir2"]) if p.get("base_ndmi_swir2") is not None else None,
                "delta_ndmi_swir2": _diff(p.get("core_ndmi_swir2"), p.get("base_ndmi_swir2")),
                "core_albedo": float(p["core_albedo"]) if p.get("core_albedo") is not None else None,
                "base_albedo": float(p["base_albedo"]) if p.get("base_albedo") is not None else None,
                "delta_albedo": _diff(p.get("core_albedo"), p.get("base_albedo")),
                "era5_t2m_c": era5_t2m_c,
                "era5_td2m_c": era5_td2m_c,
                "era5_vpd_kpa": _compute_vpd_kpa(era5_t2m_c, era5_td2m_c),
                "era5_solar_wm2": era5_solar_wm2,
                "era5_wind_speed_ms": wind_speed,
                "era5_wind_to_deg": wind_to_deg,
            }
        )

    records.sort(key=lambda r: r["acquired_at_utc"])
    return records


def extract_landsat_lst(
    latitude: float,
    longitude: float,
    start_date: str,
    end_date: str,
    core_radius_m: float = 500.0,
    baseline_inner_m: float = 1500.0,
    baseline_outer_m: float = 4000.0,
    scale: int = 30,
) -> dict[str, Any]:
    """Extract QA-screened Landsat Collection 2 surface-temperature observations."""
    scenes = extract_landsat_scene_panel(
        latitude=latitude,
        longitude=longitude,
        start_date=start_date,
        end_date=end_date,
        core_radius_m=core_radius_m,
        baseline_inner_m=baseline_inner_m,
        baseline_outer_m=baseline_outer_m,
        scale=scale,
        include_era5_match=False,
    )
    if not scenes:
        raise SourceDataUnavailable(
            f"Landsat produced no QA-valid observations for {latitude}, {longitude} from {start_date} to {end_date}."
        )
    core_vals = [s["core_lst_c"] for s in scenes]
    base_vals = [s["base_lst_c"] for s in scenes]
    dt_vals = [s["delta_t_all"] for s in scenes]
    qa_vals = [s["core_st_qa_k"] for s in scenes if s["core_st_qa_k"] is not None]
    mean_core = sum(core_vals) / len(core_vals)
    mean_base = sum(base_vals) / len(base_vals)
    mean_dt = sum(dt_vals) / len(dt_vals)
    mean_qa = sum(qa_vals) / len(qa_vals) if qa_vals else None

    return {
        "source": "USGS Landsat 8-9 Collection 2 Level-2",
        "source_url": LANDSAT_SOURCE_URL,
        "dataset_ids": list(LANDSAT_COLLECTIONS),
        "retrieved_at_utc": _utc_now(),
        "temporal_window_start": start_date,
        "temporal_window_end": end_date,
        "utm_crs": scenes[0]["utm_crs"],
        "core_lst_c": _rounded(mean_core, 2),
        "baseline_lst_c": _rounded(mean_base, 2),
        "delta_lst_c": _rounded(mean_dt, 2),
        "lst_uncertainty_mean_k": _rounded(mean_qa, 2),
        "valid_scene_count": len(scenes),
        "qa_policy": (
            "QA_PIXEL excludes fill, dilated cloud, cirrus, cloud, shadow, snow, and water; "
            "JRC GSW (<10%) & ESA WorldCover water excluded; baseline restricted to ±30m core elevation in local UTM CRS; "
            "requires >=70% core and >=50% baseline valid pixel coverage."
        ),
        "observation_manifest": [
            {"product_id": s["product_id"], "acquired_at_utc": s["acquired_at_utc"]} for s in scenes
        ],
    }


def extract_sentinel_indices(
    latitude: float,
    longitude: float,
    start_date: str,
    end_date: str,
    core_radius_m: float = 500.0,
    baseline_inner_m: float = 1500.0,
    baseline_outer_m: float = 4000.0,
    scale: int = 20,
    min_core_coverage: float = 0.70,
) -> dict[str, Any]:
    """Extract water-masked, elevation-matched Sentinel-2 L2A spectral indices (2019+ only)."""
    ee = _require_gee()
    if start_date < "2019-01-01":
        raise SourceDataUnavailable(
            f"Sentinel-2 Level-2A India coverage in GEE is incomplete before 2019 (requested {start_date}); refusing partial archive."
        )

    utm_crs = _local_utm_crs(latitude, longitude)
    core, baseline = _study_geometries(
        latitude, longitude, core_radius_m, baseline_inner_m, baseline_outer_m
    )
    masks = _static_masks(core, baseline, utm_crs)
    non_water = masks["non_water"]
    base_all_mask = masks["base_all_land_mask"]
    core_capacity = max(1, _zone_capacity_pixels(non_water, core, scale, utm_crs))
    min_core_px = max(1, int(math.ceil(min_core_coverage * core_capacity)))

    def mask_and_index(image: Any) -> Any:
        scl = image.select("SCL")
        # Exclude water (class 6): retain vegetation(4), bare(5), unclassified(7)
        valid = scl.eq(4).Or(scl.eq(5)).Or(scl.eq(7)).And(non_water)
        masked = image.updateMask(valid)
        sr = masked.select(["B2", "B4", "B8", "B8A", "B11", "B12"]).multiply(0.0001).clamp(0.0, 1.0)
        albedo = (
            sr.select("B2").multiply(0.356)
            .add(sr.select("B4").multiply(0.130))
            .add(sr.select("B8").multiply(0.373))
            .add(sr.select("B11").multiply(0.085))
            .add(sr.select("B12").multiply(0.072))
            .subtract(0.0018)
            .rename("albedo")
        )
        return ee.Image.cat(
            [
                sr.normalizedDifference(["B8", "B4"]).rename("ndvi"),
                sr.normalizedDifference(["B11", "B8"]).rename("ndbi"),
                sr.normalizedDifference(["B8A", "B12"]).rename("ndmi_swir2"),
                albedo,
            ]
        ).copyProperties(image, image.propertyNames())

    end_exclusive = _exclusive_end_date(end_date)
    raw_collection = (
        ee.ImageCollection(SENTINEL_COLLECTION)
        .filterBounds(baseline)
        .filterDate(start_date, end_exclusive)
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 50))
        .map(mask_and_index)
    )

    def annotate(image: Any) -> Any:
        c_cnt = image.select("ndvi").reduceRegion(
            reducer=ee.Reducer.count(), geometry=core, scale=scale, crs=utm_crs, maxPixels=1e8, tileScale=2
        ).get("ndvi", 0)
        b_cnt = image.select("ndvi").updateMask(base_all_mask).reduceRegion(
            reducer=ee.Reducer.count(), geometry=baseline, scale=scale, crs=utm_crs, maxPixels=1e8, tileScale=4
        ).get("ndvi", 0)
        return image.set({"dcefi_core_n": c_cnt, "dcefi_base_n": b_cnt})

    valid_collection = (
        raw_collection.map(annotate)
        .filter(ee.Filter.gte("dcefi_core_n", min_core_px))
        .filter(ee.Filter.gte("dcefi_base_n", 100))
    )
    valid_scene_count = int(_gee_get_info(valid_collection.size(), context="s2_count"))
    if not valid_scene_count:
        raise SourceDataUnavailable(
            f"Sentinel-2 produced no QA-valid observations for {latitude}, {longitude} from {start_date} to {end_date}."
        )

    # Compute per-year medians then average annual medians across multi-year windows so all years
    # carry equal weight without hitting GEE 3-year reducer memory limits.
    s_yr = int(start_date[:4])
    e_yr = int(end_date[:4])
    if e_yr > s_yr:
        annual_images = []
        for yr in range(s_yr, e_yr + 1):
            y_start = f"{yr}-01-01" if yr > s_yr else start_date
            y_end_excl = f"{yr + 1}-01-01" if yr < e_yr else end_exclusive
            yr_coll = valid_collection.filterDate(y_start, y_end_excl).select(["ndvi", "ndbi", "ndmi_swir2", "albedo"])
            annual_images.append(yr_coll.median())
        composite = ee.ImageCollection(annual_images).mean()
    else:
        composite = valid_collection.select(["ndvi", "ndbi", "ndmi_swir2", "albedo"]).median()

    core_stats = _gee_get_info(
        composite.reduceRegion(
            reducer=ee.Reducer.mean(), geometry=core, scale=scale, crs=utm_crs, maxPixels=1e8, tileScale=8
        ),
        context="s2_core_stats",
    )
    base_stats = _gee_get_info(
        composite.updateMask(base_all_mask).reduceRegion(
            reducer=ee.Reducer.mean(), geometry=baseline, scale=scale, crs=utm_crs, maxPixels=1e8, tileScale=8
        ),
        context="s2_base_stats",
    )
    if core_stats.get("ndvi") is None or base_stats.get("ndvi") is None:
        raise SourceDataUnavailable("Sentinel-2 composite has no valid zonal statistic; no result was created.")

    def _d(k: str) -> float | None:
        c, b = core_stats.get(k), base_stats.get(k)
        return _rounded(float(c) - float(b), 4) if (c is not None and b is not None) else None

    return {
        "source": "Copernicus Sentinel-2 Level-2A",
        "source_url": SENTINEL_SOURCE_URL,
        "dataset_id": SENTINEL_COLLECTION,
        "retrieved_at_utc": _utc_now(),
        "temporal_window_start": start_date,
        "temporal_window_end": end_date,
        "utm_crs": utm_crs,
        "ndvi_core": _rounded(core_stats.get("ndvi"), 4),
        "ndvi_baseline": _rounded(base_stats.get("ndvi"), 4),
        "delta_ndvi": _d("ndvi"),
        "ndbi_core": _rounded(core_stats.get("ndbi"), 4),
        "ndbi_baseline": _rounded(base_stats.get("ndbi"), 4),
        "delta_ndbi": _d("ndbi"),
        "ndmi_swir2_core": _rounded(core_stats.get("ndmi_swir2"), 4),
        "ndmi_swir2_baseline": _rounded(base_stats.get("ndmi_swir2"), 4),
        "delta_ndmi_swir2": _d("ndmi_swir2"),
        "albedo_core": _rounded(core_stats.get("albedo"), 4),
        "albedo_baseline": _rounded(base_stats.get("albedo"), 4),
        "delta_albedo": _d("albedo"),
        "valid_scene_count": valid_scene_count,
        "analysis_scale_m": scale,
        "qa_policy": (
            "SCL restricts to classes {4,5,7} excluding water(6); JRC GSW (<10%) excluded; "
            "baseline ±30m DEM matched in local UTM CRS; requires >=70% core coverage."
        ),
        "observation_manifest": _observation_manifest(valid_collection, "PRODUCT_ID"),
    }


def extract_era5_climate(
    latitude: float,
    longitude: float,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    """Extract ERA5-Land regional covariates without spatial fallback or imputation."""
    ee = _require_gee()
    point = ee.Geometry.Point([longitude, latitude])
    land_sample = point.buffer(12000)
    end_exclusive = _exclusive_end_date(end_date)
    collection = (
        ee.ImageCollection(ERA5_COLLECTION)
        .filterBounds(land_sample)
        .filterDate(start_date, end_exclusive)
        .select(["temperature_2m", "dewpoint_temperature_2m", "surface_solar_radiation_downwards_hourly"])
    )
    hour_count = int(_gee_get_info(collection.size(), context="era5_count"))
    if not hour_count:
        raise SourceDataUnavailable(
            f"ERA5-Land contains no hourly observations from {start_date} to {end_date}."
        )
    statistics = _gee_get_info(
        collection.mean().reduceRegion(
            reducer=ee.Reducer.mean(), geometry=land_sample, scale=11132, maxPixels=1e8
        ),
        context="era5_mean",
    )
    temperature_kelvin = statistics.get("temperature_2m")
    radiation_joules_m2_hour = statistics.get("surface_solar_radiation_downwards_hourly")
    if temperature_kelvin is None or radiation_joules_m2_hour is None:
        raise SourceDataUnavailable("ERA5-Land has no valid grid-cell statistic; no result was created.")
    t2m_c = float(temperature_kelvin) - 273.15
    td2m_c = float(statistics["dewpoint_temperature_2m"]) - 273.15 if statistics.get("dewpoint_temperature_2m") is not None else None
    return {
        "source": "ECMWF ERA5-Land hourly reanalysis",
        "source_url": ERA5_SOURCE_URL,
        "dataset_id": ERA5_COLLECTION,
        "retrieved_at_utc": _utc_now(),
        "temporal_window_start": start_date,
        "temporal_window_end": end_date,
        "ambient_temp_2m_c": _rounded(t2m_c, 2),
        "dewpoint_temp_2m_c": _rounded(td2m_c, 2),
        "vpd_kpa": _rounded(_compute_vpd_kpa(t2m_c, td2m_c), 3),
        "surface_solar_radiation_mj_m2_per_hour": _rounded(float(radiation_joules_m2_hour) / 1e6, 3),
        "surface_solar_irradiance_w_m2": _rounded(float(radiation_joules_m2_hour) / 3600.0, 2),
        "hour_count": hour_count,
        "sampling_method": "Mean of ERA5-Land hourly grid-cell values over a 12km buffer to avoid coastal ocean-mask drops.",
    }


def extract_diurnal_modis_viirs(
    latitude: float,
    longitude: float,
    start_date: str,
    end_date: str,
    core_radius_m: float = 500.0,
    baseline_inner_m: float = 2000.0,
    baseline_outer_m: float = 5000.0,
    sensors: tuple[str, ...] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Extract paired daily/nightly MODIS Terra/Aqua & VIIRS LST scenes (water/DEM masked).

    Note: VIIRS `LST_1KM` is ALREADY in Kelvin (subtract 273.15 directly).
    MODIS `LST_Day_1km` / `LST_Night_1km` use 0.02 K/DN scale factor.
    Date ranges longer than 5 years are automatically split into <=5-year chunks to stay
    well below Earth Engine's 5,000-element RPC serialization limit.
    """
    ee = _require_gee()
    utm_crs = _local_utm_crs(latitude, longitude)
    core, baseline = _study_geometries(latitude, longitude, core_radius_m, baseline_inner_m, baseline_outer_m)
    masks = _static_masks(core, baseline, utm_crs)
    non_water = masks["non_water"]
    base_all_mask = masks["base_all_land_mask"]

    # Build <=5-year inclusive date chunks
    s_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
    e_dt = datetime.strptime(end_date, "%Y-%m-%d").date()
    date_chunks: list[tuple[str, str]] = []
    cur = s_dt
    while cur <= e_dt:
        chunk_end = min(e_dt, datetime(cur.year + 4, 12, 31).date())
        date_chunks.append((cur.isoformat(), _exclusive_end_date(chunk_end.isoformat())))
        cur = chunk_end + timedelta(days=1)

    sensor_specs = {
        "modis_terra_day": (MODIS_TERRA_COLLECTION, "LST_Day_1km", "QC_Day", 0.02, False, "terra_day"),
        "modis_terra_night": (MODIS_TERRA_COLLECTION, "LST_Night_1km", "QC_Night", 0.02, False, "terra_night"),
        "modis_aqua_day": (MODIS_AQUA_COLLECTION, "LST_Day_1km", "QC_Day", 0.02, False, "aqua_day"),
        "modis_aqua_night": (MODIS_AQUA_COLLECTION, "LST_Night_1km", "QC_Night", 0.02, False, "aqua_night"),
        "viirs_day": (VIIRS_DAY_COLLECTION, "LST_1KM", "QC", 1.0, True, "viirs_day"),
        "viirs_night": (VIIRS_NIGHT_COLLECTION, "LST_1KM", "QC", 1.0, True, "viirs_night"),
    }
    selected = sensors or tuple(sensor_specs.keys())

    def _run_sensor(
        collection_id: str,
        lst_band: str,
        qc_band: str,
        scale_factor: float,
        check_viirs_cloud: bool,
        tag: str,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen_dates: set[str] = set()
        for c_start, c_end_excl in date_chunks:
            coll = ee.ImageCollection(collection_id).filterBounds(core).filterDate(c_start, c_end_excl)

            def mapper(img: Any) -> Any:
                qc = img.select(qc_band)
                valid = qc.bitwiseAnd(3).eq(0)
                if check_viirs_cloud:
                    valid = valid.And(qc.rightShift(4).bitwiseAnd(3).eq(0))
                lst_c = img.select(lst_band).multiply(scale_factor).subtract(273.15).rename("lst_c")
                valid = valid.And(lst_c.gt(-20.0)).And(lst_c.lt(85.0))
                c_val = lst_c.updateMask(valid.And(non_water)).reduceRegion(
                    reducer=ee.Reducer.mean(), geometry=core, scale=1000, crs=utm_crs, maxPixels=1e7
                ).get("lst_c")
                b_stats = lst_c.updateMask(valid.And(base_all_mask)).reduceRegion(
                    reducer=ee.Reducer.mean().combine(ee.Reducer.count(), "", True),
                    geometry=baseline,
                    scale=1000,
                    crs=utm_crs,
                    maxPixels=1e7,
                )
                return ee.Feature(
                    None,
                    {
                        "time_start": img.get("system:time_start"),
                        "core_lst_c": c_val,
                        "base_lst_c": b_stats.get("lst_c_mean"),
                        "base_n": b_stats.get("lst_c_count"),
                    },
                )

            fc = (
                coll.map(mapper)
                .filter(ee.Filter.notNull(["core_lst_c", "base_lst_c"]))
                .filter(ee.Filter.gte("base_n", 15))
            )
            info = _gee_get_info(fc, context=f"diurnal_{tag}({latitude:.3f},{longitude:.3f},{c_start})")
            for feat in info.get("features", []):
                p = feat.get("properties", {})
                ts = p.get("time_start")
                if ts is None:
                    continue
                dt_utc = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
                date_str = dt_utc.date().isoformat()
                if date_str in seen_dates:
                    continue
                seen_dates.add(date_str)
                c_lst = float(p["core_lst_c"])
                b_lst = float(p["base_lst_c"])
                out.append(
                    {
                        "date_utc": date_str,
                        "year": dt_utc.year,
                        "month": dt_utc.month,
                        "season": _imd_season(dt_utc.month),
                        "core_lst_c": c_lst,
                        "base_lst_c": b_lst,
                        "delta_t": c_lst - b_lst,
                        "base_n": int(p.get("base_n") or 0),
                    }
                )
        out.sort(key=lambda r: r["date_utc"])
        return out

    return {k: _run_sensor(*sensor_specs[k]) for k in selected}


def extract_radial_plume_profile(
    latitude: float,
    longitude: float,
    start_date: str,
    end_date: str,
    ring_edges_m: list[tuple[int, int]] | None = None,
    scale: int = 30,
) -> dict[str, Any]:
    """Extract water/elevation-masked concentric Landsat 8/9 LST rings (0–4000 m)."""
    ee = _require_gee()
    edges = ring_edges_m or [
        (0, 150),
        (150, 300),
        (300, 500),
        (500, 750),
        (750, 1000),
        (1000, 1500),
        (1500, 2500),
        (2500, 4000),
    ]
    utm_crs = _local_utm_crs(latitude, longitude)
    point = ee.Geometry.Point([longitude, latitude])
    core = point.buffer(250)
    outer_geom = point.buffer(edges[-1][1])
    masks = _static_masks(core, outer_geom, utm_crs)
    land_mask = masks["base_all_land_mask"]
    end_exclusive = _exclusive_end_date(end_date)

    def mask_lst(img: Any) -> Any:
        qa = img.select("QA_PIXEL")
        valid = (
            qa.bitwiseAnd(1).eq(0)
            .And(qa.bitwiseAnd(1 << 1).eq(0))
            .And(qa.bitwiseAnd(1 << 2).eq(0))
            .And(qa.bitwiseAnd(1 << 3).eq(0))
            .And(qa.bitwiseAnd(1 << 4).eq(0))
            .And(qa.bitwiseAnd(1 << 5).eq(0))
            .And(qa.bitwiseAnd(1 << 7).eq(0))
        )
        lst_c = img.select("ST_B10").multiply(0.00341802).add(149.0).subtract(273.15).rename("lst_c")
        return lst_c.updateMask(valid.And(land_mask).And(lst_c.gt(-10.0)).And(lst_c.lt(85.0)))

    coll = (
        ee.ImageCollection(LANDSAT_COLLECTIONS[0])
        .merge(ee.ImageCollection(LANDSAT_COLLECTIONS[1]))
        .filterBounds(outer_geom)
        .filterDate(start_date, end_exclusive)
        .map(mask_lst)
    )
    comp = coll.median()

    ring_features = []
    for r_in, r_out in edges:
        geom = point.buffer(r_out) if r_in == 0 else point.buffer(r_out).difference(point.buffer(r_in))
        ring_features.append(
            ee.Feature(geom, {"r_in": r_in, "r_out": r_out, "r_mid": 0.5 * (r_in + r_out)})
        )
    ring_fc = ee.FeatureCollection(ring_features)
    reduced = comp.reduceRegions(
        collection=ring_fc,
        reducer=ee.Reducer.mean().combine(ee.Reducer.count(), "", True),
        scale=scale,
        crs=utm_crs,
    )
    info = _gee_get_info(reduced, context=f"radial_profile({latitude:.4f},{longitude:.4f})")
    rings = []
    for feat in info.get("features", []):
        p = feat.get("properties", {})
        rings.append(
            {
                "r_in_m": int(p["r_in"]),
                "r_out_m": int(p["r_out"]),
                "r_mid_m": float(p["r_mid"]),
                "lst_c": float(p["mean"]) if p.get("mean") is not None else None,
                "n_pixels": int(p.get("count") or 0),
            }
        )
    rings.sort(key=lambda r: r["r_in_m"])
    return {
        "utm_crs": utm_crs,
        "core_elev_m": round(masks["core_elev_m"], 1),
        "rings": rings,
    }


def extract_upwind_downwind_profiles(
    latitude: float,
    longitude: float,
    start_date: str,
    end_date: str,
    ring_edges_m: list[tuple[int, int]] | None = None,
    min_wind_speed_ms: float = 1.0,
    scale: int = 30,
) -> list[dict[str, Any]]:
    """Extract scene-level 90°-sector downwind vs. upwind LST profiles at 8 concentric rings."""
    ee = _require_gee()
    edges = ring_edges_m or [
        (0, 150),
        (150, 300),
        (300, 500),
        (500, 750),
        (750, 1000),
        (1000, 1500),
        (1500, 2500),
        (2500, 4000),
    ]
    utm_crs = _local_utm_crs(latitude, longitude)
    point = ee.Geometry.Point([longitude, latitude])
    core = point.buffer(250)
    outer_geom = point.buffer(edges[-1][1])
    masks = _static_masks(core, outer_geom, utm_crs)
    land_mask = masks["base_all_land_mask"]
    end_exclusive = _exclusive_end_date(end_date)

    # Pixel azimuth (degrees clockwise from North) relative to site centroid
    lonlat = ee.Image.pixelLonLat()
    cos_lat = math.cos(math.radians(latitude))
    dx = lonlat.select("longitude").subtract(longitude).multiply(cos_lat)
    dy = lonlat.select("latitude").subtract(latitude)
    bearing_deg = dx.atan2(dy).multiply(180.0 / math.pi).add(360.0).mod(360.0)

    # Pre-build ring mask bands on the fly using exact UTM pixel coordinates
    utm_pt = point.transform(utm_crs, 1)
    pt_coords = ee.List(utm_pt.coordinates())
    px_img = ee.Image.pixelCoordinates(utm_crs)
    r_m_img = (
        px_img.select("x").subtract(ee.Number(pt_coords.get(0))).pow(2)
        .add(px_img.select("y").subtract(ee.Number(pt_coords.get(1))).pow(2))
        .sqrt()
    )

    era5_coll = ee.ImageCollection(ERA5_COLLECTION).select(["u_component_of_wind_10m", "v_component_of_wind_10m"])
    land_sample = point.buffer(12000)

    landsat_coll = (
        ee.ImageCollection(LANDSAT_COLLECTIONS[0])
        .merge(ee.ImageCollection(LANDSAT_COLLECTIONS[1]))
        .filterBounds(outer_geom)
        .filterDate(start_date, end_exclusive)
    )

    def map_scene(image: Any) -> Any:
        t_ms = ee.Number(image.get("system:time_start"))
        wind_img = era5_coll.filterDate(ee.Date(t_ms.subtract(3600000)), ee.Date(t_ms.add(3600000))).mean()
        wind_stats = wind_img.reduceRegion(reducer=ee.Reducer.mean(), geometry=land_sample, scale=11132, maxPixels=1e6)
        u = ee.Number(wind_stats.get("u_component_of_wind_10m"))
        v = ee.Number(wind_stats.get("v_component_of_wind_10m"))
        ws = u.pow(2).add(v.pow(2)).sqrt()
        wind_to = u.atan2(v).multiply(180.0 / math.pi).add(360.0).mod(360.0)
        wind_from = wind_to.add(180.0).mod(360.0)

        # Shortest angular difference in degrees
        diff_down = bearing_deg.subtract(wind_to).add(540.0).mod(360.0).subtract(180.0).abs()
        diff_up = bearing_deg.subtract(wind_from).add(540.0).mod(360.0).subtract(180.0).abs()
        down_mask = diff_down.lte(45.0)
        up_mask = diff_up.lte(45.0)

        qa = image.select("QA_PIXEL")
        qa_clear = (
            qa.bitwiseAnd(1).eq(0)
            .And(qa.bitwiseAnd(1 << 1).eq(0))
            .And(qa.bitwiseAnd(1 << 2).eq(0))
            .And(qa.bitwiseAnd(1 << 3).eq(0))
            .And(qa.bitwiseAnd(1 << 4).eq(0))
            .And(qa.bitwiseAnd(1 << 5).eq(0))
            .And(qa.bitwiseAnd(1 << 7).eq(0))
        )
        lst_c = image.select("ST_B10").multiply(0.00341802).add(149.0).subtract(273.15).rename("lst_c")
        valid = qa_clear.And(land_mask).And(lst_c.gt(-10.0)).And(lst_c.lt(85.0))
        lst_clean = lst_c.updateMask(valid)

        bands = []
        for r_in, r_out in edges:
            ring_m = r_m_img.gte(r_in).And(r_m_img.lt(r_out))
            bands.append(lst_clean.updateMask(ring_m.And(down_mask)).rename(f"dw_{r_in}_{r_out}"))
            bands.append(lst_clean.updateMask(ring_m.And(up_mask)).rename(f"uw_{r_in}_{r_out}"))
        stacked = ee.Image.cat(bands)
        stats = stacked.reduceRegion(
            reducer=ee.Reducer.mean(),
            geometry=outer_geom,
            scale=scale,
            crs=utm_crs,
            maxPixels=1e8,
        )
        return ee.Feature(
            None,
            stats.combine(
                {
                    "product_id": image.get("LANDSAT_PRODUCT_ID"),
                    "time_start": t_ms,
                    "wind_speed_ms": ws,
                    "wind_to_deg": wind_to,
                },
                True,
            ),
        )

    fc = landsat_coll.map(map_scene).filter(ee.Filter.gte("wind_speed_ms", min_wind_speed_ms))
    info = _gee_get_info(fc, context=f"upwind_downwind({latitude:.4f},{longitude:.4f})")

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for feat in info.get("features", []):
        p = feat.get("properties", {})
        pid = p.get("product_id")
        if pid and pid in seen:
            continue
        if pid:
            seen.add(pid)
        # Keep only scenes where outer ring has valid upwind & downwind readings
        row: dict[str, Any] = {
            "product_id": pid,
            "acquired_at_utc": datetime.fromtimestamp(p["time_start"] / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "wind_speed_ms": float(p["wind_speed_ms"]),
            "wind_to_deg": float(p["wind_to_deg"]),
        }
        valid_bins = 0
        for r_in, r_out in edges:
            dw = p.get(f"dw_{r_in}_{r_out}")
            uw = p.get(f"uw_{r_in}_{r_out}")
            row[f"dw_{r_in}_{r_out}"] = float(dw) if dw is not None else None
            row[f"uw_{r_in}_{r_out}"] = float(uw) if uw is not None else None
            if dw is not None and uw is not None:
                valid_bins += 1
        if valid_bins >= 6:
            out.append(row)
    return out


def extract_site_morphology_and_population(
    latitude: float,
    longitude: float,
    core_radius_m: float = 250.0,
    baseline_inner_m: float = 1500.0,
    baseline_outer_m: float = 4000.0,
    pop_radii_m: tuple[int, ...] = (250, 500, 1000, 1500, 2000),
) -> dict[str, Any]:
    """Extract LCZ, Copernicus DEM, ESA WorldCover fractions, Open Buildings v3, and WorldPop 2024."""
    ee = _require_gee()
    utm_crs = _local_utm_crs(latitude, longitude)
    point = ee.Geometry.Point([longitude, latitude])
    core, baseline = _study_geometries(latitude, longitude, core_radius_m, baseline_inner_m, baseline_outer_m)

    lcz_img = ee.ImageCollection(LCZ_COLLECTION).mosaic()
    lcz_res = _gee_get_info(
        lcz_img.reduceRegion(reducer=ee.Reducer.mode(), geometry=core, scale=100, crs=utm_crs, maxPixels=1e7),
        context="lcz_core",
    )

    dem = ee.ImageCollection(COP_DEM_COLLECTION).filterBounds(baseline).mosaic().select("DEM")
    dem_core = _gee_get_info(
        dem.reduceRegion(
            reducer=ee.Reducer.median().combine(ee.Reducer.stdDev(), "", True),
            geometry=core,
            scale=30,
            crs=utm_crs,
            maxPixels=1e7,
        ),
        context="dem_core",
    )

    wc = ee.ImageCollection(WORLDCOVER_COLLECTION).first().select("Map")
    core_wc_hist = _gee_get_info(
        wc.reduceRegion(reducer=ee.Reducer.frequencyHistogram(), geometry=core, scale=10, crs=utm_crs, maxPixels=1e8),
        context="wc_core",
    ).get("Map", {}) or {}
    base_wc_hist = _gee_get_info(
        wc.reduceRegion(reducer=ee.Reducer.frequencyHistogram(), geometry=baseline, scale=10, crs=utm_crs, maxPixels=1e8),
        context="wc_base",
    ).get("Map", {}) or {}

    def _fracs(hist: dict[str, float]) -> dict[str, float]:
        tot = sum(float(v) for v in hist.values()) or 1.0
        built = float(hist.get("50", 0.0)) / tot
        trees = float(hist.get("10", 0.0)) / tot
        veg_other = sum(float(hist.get(str(c), 0.0)) for c in (20, 30, 40, 90, 95)) / tot
        bare = float(hist.get("60", 0.0)) / tot
        water = float(hist.get("80", 0.0)) / tot
        return {
            "built_frac": round(built, 4),
            "tree_frac": round(trees, 4),
            "other_veg_frac": round(veg_other, 4),
            "bare_frac": round(bare, 4),
            "water_frac": round(water, 4),
        }

    # Google Open Buildings v3 inside core
    ob_fc = ee.FeatureCollection(OPEN_BUILDINGS_COLLECTION).filterBounds(core).filter(ee.Filter.gte("confidence", 0.65))
    ob_stats = _gee_get_info(
        ee.Dictionary(
            {
                "count": ob_fc.size(),
                "area_m2": ob_fc.aggregate_sum("area_in_meters"),
            }
        ),
        context="open_buildings",
    )
    bldg_count = int(ob_stats.get("count") or 0)
    bldg_area_m2 = float(ob_stats.get("area_m2") or 0.0)
    core_area_m2 = math.pi * (core_radius_m ** 2)

    # WorldPop R2025A year 2024 population rings
    wp_2024 = ee.ImageCollection(WORLDPOP_COLLECTION).filterBounds(point.buffer(max(pop_radii_m) + 500)).filter(ee.Filter.eq("year", 2024)).mosaic()
    pop_features = [ee.Feature(point.buffer(r), {"r_m": r}) for r in pop_radii_m]
    pop_fc = wp_2024.reduceRegions(
        collection=ee.FeatureCollection(pop_features),
        reducer=ee.Reducer.sum(),
        scale=100,
        crs=utm_crs,
    )
    pop_info = _gee_get_info(pop_fc, context="worldpop_rings")
    pop_by_radius = {}
    for feat in pop_info.get("features", []):
        p = feat.get("properties", {})
        pop_by_radius[str(int(p["r_m"]))] = round(float(p.get("sum") or 0.0), 1)

    return {
        "lcz_class": int(lcz_res["LCZ_Filter"]) if lcz_res.get("LCZ_Filter") is not None else None,
        "lcz_probability": int(lcz_res["LCZ_Probability"]) if lcz_res.get("LCZ_Probability") is not None else None,
        "dem_elev_m": _rounded(dem_core.get("DEM_median"), 1),
        "dem_sd_m": _rounded(dem_core.get("DEM_stdDev"), 2),
        "worldcover_core": _fracs(core_wc_hist),
        "worldcover_baseline": _fracs(base_wc_hist),
        "open_buildings_count": bldg_count,
        "open_buildings_area_m2": round(bldg_area_m2, 1),
        "building_coverage_ratio": round(min(1.0, bldg_area_m2 / core_area_m2), 4),
        "worldpop_2024_by_radius_m": pop_by_radius,
    }


def extract_cluster_features(cluster: dict[str, Any], start_date: str, end_date: str) -> dict[str, Any]:
    """Return a provenance-rich record composed only of successful source observations."""
    latitude, longitude = cluster["latitude"], cluster["longitude"]
    core_radius_m = cluster.get("core_radius_m", 500)
    baseline_inner_m = cluster.get("baseline_ring_inner_m", 1500)
    baseline_outer_m = cluster.get("baseline_ring_outer_m", 4000)

    landsat = extract_landsat_lst(
        latitude,
        longitude,
        start_date,
        end_date,
        core_radius_m,
        baseline_inner_m,
        baseline_outer_m,
    )
    sentinel = extract_sentinel_indices(
        latitude,
        longitude,
        start_date,
        end_date,
        core_radius_m,
        baseline_inner_m,
        baseline_outer_m,
    )
    era5 = extract_era5_climate(latitude, longitude, start_date, end_date)

    return {
        "study_site_id": cluster["id"],
        "study_site_label": cluster["name"],
        "latitude": latitude,
        "longitude": longitude,
        "core_radius_m": core_radius_m,
        "baseline_ring_inner_m": baseline_inner_m,
        "baseline_ring_outer_m": baseline_outer_m,
        "temporal_window_start": start_date,
        "temporal_window_end": end_date,
        "retrieved_at_utc": _utc_now(),
        "landsat": landsat,
        "sentinel_2": sentinel,
        "era5_land": era5,
    }
