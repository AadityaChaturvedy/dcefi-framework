"""Source-only Earth-observation ingestion for DCEFI study locations.

This module never substitutes synthetic values. Each extractor either returns a
source-backed observation with its provenance or raises ``SourceDataUnavailable``.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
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


def _observation_manifest(collection: Any, product_property: str) -> list[dict[str, str | None]]:
    """Return product identifiers and acquisition times for a collection."""
    ordered = collection.sort("system:time_start")
    identifiers = ordered.aggregate_array(product_property).getInfo()
    indices = ordered.aggregate_array("system:index").getInfo()
    timestamps = ordered.aggregate_array("system:time_start").getInfo()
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


def _valid_pixel_collection(collection: Any, band: str, core_geom: Any, baseline_geom: Any, scale: int) -> Any:
    """Keep images with at least one QA-valid pixel in both study zones."""
    ee = _require_gee()

    def annotate(image: Any) -> Any:
        core_count = image.select(band).reduceRegion(
            reducer=ee.Reducer.count(),
            geometry=core_geom,
            scale=scale,
            maxPixels=1e8,
        ).get(band, 0)
        baseline_count = image.select(band).reduceRegion(
            reducer=ee.Reducer.count(),
            geometry=baseline_geom,
            scale=scale,
            maxPixels=1e8,
        ).get(band, 0)
        return image.set(
            {
                "dcefi_core_valid_pixel_count": core_count,
                "dcefi_baseline_valid_pixel_count": baseline_count,
            }
        )

    return (
        collection.map(annotate)
        .filter(ee.Filter.gte("dcefi_core_valid_pixel_count", 1))
        .filter(ee.Filter.gte("dcefi_baseline_valid_pixel_count", 1))
    )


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
    ee = _require_gee()
    core, baseline = _study_geometries(
        latitude, longitude, core_radius_m, baseline_inner_m, baseline_outer_m
    )

    def mask_landsat(image: Any) -> Any:
        qa = image.select("QA_PIXEL")
        valid = (
            qa.bitwiseAnd(1).eq(0)
            .And(qa.bitwiseAnd(1 << 1).eq(0))
            .And(qa.bitwiseAnd(1 << 2).eq(0))
            .And(qa.bitwiseAnd(1 << 3).eq(0))
            .And(qa.bitwiseAnd(1 << 4).eq(0))
            .And(qa.bitwiseAnd(1 << 5).eq(0))
        )
        lst_celsius = (
            image.select("ST_B10")
            .multiply(0.00341802)
            .add(149.0)
            .subtract(273.15)
            .rename("lst_celsius")
        )
        uncertainty_kelvin = image.select("ST_QA").multiply(0.01).rename("lst_uncertainty_kelvin")
        return image.addBands([lst_celsius, uncertainty_kelvin]).updateMask(valid)

    point = ee.Geometry.Point([longitude, latitude])
    raw_collection = (
        ee.ImageCollection(LANDSAT_COLLECTIONS[0])
        .merge(ee.ImageCollection(LANDSAT_COLLECTIONS[1]))
        .filterBounds(point)
        .filterDate(start_date, end_date)
        .map(mask_landsat)
    )
    valid_collection = _valid_pixel_collection(raw_collection, "lst_celsius", core, baseline, scale)
    valid_scene_count = valid_collection.size().getInfo()
    if not valid_scene_count:
        raise SourceDataUnavailable(
            f"Landsat produced no QA-valid observations for {latitude}, {longitude} from {start_date} to {end_date}."
        )

    composite = valid_collection.select(["lst_celsius", "lst_uncertainty_kelvin"]).median()
    core_stats = composite.reduceRegion(
        reducer=ee.Reducer.mean(), geometry=core, scale=scale, maxPixels=1e8
    ).getInfo()
    baseline_stats = composite.select("lst_celsius").reduceRegion(
        reducer=ee.Reducer.mean(), geometry=baseline, scale=scale, maxPixels=1e8
    ).getInfo()
    core_lst = core_stats.get("lst_celsius")
    baseline_lst = baseline_stats.get("lst_celsius")
    if core_lst is None or baseline_lst is None:
        raise SourceDataUnavailable("Landsat composite has no valid zonal statistic; no result was created.")

    return {
        "source": "USGS Landsat 8-9 Collection 2 Level-2",
        "source_url": LANDSAT_SOURCE_URL,
        "dataset_ids": list(LANDSAT_COLLECTIONS),
        "retrieved_at_utc": _utc_now(),
        "temporal_window_start": start_date,
        "temporal_window_end": end_date,
        "core_lst_c": _rounded(core_lst, 2),
        "baseline_lst_c": _rounded(baseline_lst, 2),
        "delta_lst_c": _rounded(float(core_lst) - float(baseline_lst), 2),
        "lst_uncertainty_mean_k": _rounded(core_stats.get("lst_uncertainty_kelvin"), 2),
        "valid_scene_count": int(valid_scene_count),
        "qa_policy": "QA_PIXEL excludes fill, cloud, dilated cloud, cirrus, cloud shadow, and snow; each retained scene has valid pixels in both zones.",
        "observation_manifest": _observation_manifest(valid_collection, "LANDSAT_PRODUCT_ID"),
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
) -> dict[str, Any]:
    """Extract QA-screened Sentinel-2 Level-2A spectral-index observations."""
    ee = _require_gee()
    core, baseline = _study_geometries(
        latitude, longitude, core_radius_m, baseline_inner_m, baseline_outer_m
    )

    def mask_and_index(image: Any) -> Any:
        scl = image.select("SCL")
        valid = scl.gte(4).And(scl.lte(7))
        masked = image.updateMask(valid)
        return ee.Image.cat(
            [
                masked.normalizedDifference(["B8", "B4"]).rename("ndvi"),
                masked.normalizedDifference(["B3", "B8"]).rename("ndwi"),
                masked.normalizedDifference(["B11", "B8"]).rename("ndbi"),
            ]
        ).copyProperties(image, image.propertyNames())

    point = ee.Geometry.Point([longitude, latitude])
    raw_collection = (
        ee.ImageCollection(SENTINEL_COLLECTION)
        .filterBounds(point)
        .filterDate(start_date, end_date)
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 80))
        .map(mask_and_index)
    )
    valid_collection = _valid_pixel_collection(raw_collection, "ndvi", core, baseline, scale)
    valid_scene_count = valid_collection.size().getInfo()
    if not valid_scene_count:
        raise SourceDataUnavailable(
            f"Sentinel-2 produced no QA-valid observations for {latitude}, {longitude} from {start_date} to {end_date}."
        )

    composite = valid_collection.select(["ndvi", "ndwi", "ndbi"]).median()
    core_stats = composite.reduceRegion(
        reducer=ee.Reducer.mean(), geometry=core, scale=scale, maxPixels=1e8
    ).getInfo()
    baseline_stats = composite.select("ndvi").reduceRegion(
        reducer=ee.Reducer.mean(), geometry=baseline, scale=scale, maxPixels=1e8
    ).getInfo()
    core_ndvi = core_stats.get("ndvi")
    baseline_ndvi = baseline_stats.get("ndvi")
    if core_ndvi is None or baseline_ndvi is None:
        raise SourceDataUnavailable("Sentinel-2 composite has no valid zonal statistic; no result was created.")

    return {
        "source": "Copernicus Sentinel-2 Level-2A",
        "source_url": SENTINEL_SOURCE_URL,
        "dataset_id": SENTINEL_COLLECTION,
        "retrieved_at_utc": _utc_now(),
        "temporal_window_start": start_date,
        "temporal_window_end": end_date,
        "ndvi_core": _rounded(core_ndvi, 3),
        "ndvi_baseline": _rounded(baseline_ndvi, 3),
        "delta_ndvi": _rounded(float(core_ndvi) - float(baseline_ndvi), 3),
        "ndwi_core": _rounded(core_stats.get("ndwi"), 3),
        "ndbi_core": _rounded(core_stats.get("ndbi"), 3),
        "valid_scene_count": int(valid_scene_count),
        "analysis_scale_m": scale,
        "qa_policy": "SCL retains only classes 4-7; each retained scene has valid pixels in both zones. All indices are reduced at 20 m because B11 and SCL are 20 m products.",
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
    collection = (
        ee.ImageCollection(ERA5_COLLECTION)
        .filterBounds(point)
        .filterDate(start_date, end_date)
        .select(["temperature_2m", "surface_solar_radiation_downwards_hourly"])
    )
    hour_count = collection.size().getInfo()
    if not hour_count:
        raise SourceDataUnavailable(
            f"ERA5-Land contains no hourly observations from {start_date} to {end_date}."
        )
    statistics = collection.mean().reduceRegion(
        reducer=ee.Reducer.mean(), geometry=point, scale=11132, maxPixels=1e8
    ).getInfo()
    temperature_kelvin = statistics.get("temperature_2m")
    radiation_joules_m2_hour = statistics.get("surface_solar_radiation_downwards_hourly")
    if temperature_kelvin is None or radiation_joules_m2_hour is None:
        raise SourceDataUnavailable("ERA5-Land has no valid grid-cell statistic; no result was created.")
    return {
        "source": "ECMWF ERA5-Land hourly reanalysis",
        "source_url": ERA5_SOURCE_URL,
        "dataset_id": ERA5_COLLECTION,
        "retrieved_at_utc": _utc_now(),
        "temporal_window_start": start_date,
        "temporal_window_end": end_date,
        "ambient_temp_2m_c": _rounded(float(temperature_kelvin) - 273.15, 2),
        "surface_solar_radiation_mj_m2_per_hour": _rounded(float(radiation_joules_m2_hour) / 1e6, 3),
        "hour_count": int(hour_count),
        "sampling_method": "Mean of ERA5-Land hourly grid-cell values at the study-point location; a regional covariate, not an on-site measurement.",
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
