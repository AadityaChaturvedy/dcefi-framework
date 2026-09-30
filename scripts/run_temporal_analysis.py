#!/usr/bin/env python3
"""Annual source-backed Earth-observation analysis for DCEFI study locations."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.ingestion import (
    SourceDataUnavailable,
    extract_era5_climate,
    extract_landsat_lst,
    extract_sentinel_indices,
    init_gee,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("temporal_analysis")


def run_temporal_analysis(cluster: dict, start_year: int = 2017, end_year: int = 2024) -> list[dict]:
    """Return annual observations; missing Sentinel-2 coverage is explicit, never imputed."""
    site_id = cluster["id"]
    label = cluster["name"]
    latitude = cluster["latitude"]
    longitude = cluster["longitude"]
    core_radius_m = cluster.get("core_radius_m", 500)
    baseline_inner_m = cluster.get("baseline_ring_inner_m", 1500)
    baseline_outer_m = cluster.get("baseline_ring_outer_m", 4000)

    logger.info("Annual source-backed analysis for %s (%s) from %s to %s", label, site_id, start_year, end_year)
    records: list[dict] = []

    for year in range(start_year, end_year + 1):
        start_date = f"{year}-01-01"
        end_date = f"{year}-12-31"
        landsat = extract_landsat_lst(
            latitude, longitude, start_date, end_date, core_radius_m, baseline_inner_m, baseline_outer_m
        )
        era5 = extract_era5_climate(latitude, longitude, start_date, end_date)
        try:
            sentinel = extract_sentinel_indices(
                latitude, longitude, start_date, end_date, core_radius_m, baseline_inner_m, baseline_outer_m
            )
            sentinel_values = {
                "ndvi_core": sentinel["ndvi_core"],
                "ndvi_baseline": sentinel["ndvi_baseline"],
                "delta_ndvi": sentinel["delta_ndvi"],
                "ndwi_core": sentinel["ndwi_core"],
                "ndbi_core": sentinel["ndbi_core"],
                "sentinel_valid_scene_count": sentinel["valid_scene_count"],
                "sentinel_source_url": sentinel["source_url"],
                "sentinel_status": "available",
                "sentinel_missing_reason": None,
                "sentinel_observation_manifest": sentinel["observation_manifest"],
            }
        except SourceDataUnavailable as exc:
            sentinel_values = {
                "ndvi_core": None,
                "ndvi_baseline": None,
                "delta_ndvi": None,
                "ndwi_core": None,
                "ndbi_core": None,
                "sentinel_valid_scene_count": 0,
                "sentinel_source_url": None,
                "sentinel_status": "not_available",
                "sentinel_missing_reason": str(exc),
                "sentinel_observation_manifest": [],
            }

        records.append(
            {
                "study_site_id": site_id,
                "study_site_label": label,
                "year": year,
                "temporal_window_start": start_date,
                "temporal_window_end": end_date,
                "core_lst_c": landsat["core_lst_c"],
                "baseline_lst_c": landsat["baseline_lst_c"],
                "delta_lst_c": landsat["delta_lst_c"],
                "lst_uncertainty_mean_k": landsat["lst_uncertainty_mean_k"],
                "landsat_valid_scene_count": landsat["valid_scene_count"],
                "landsat_source_url": landsat["source_url"],
                "landsat_observation_manifest": landsat["observation_manifest"],
                "ambient_temp_2m_c": era5["ambient_temp_2m_c"],
                "surface_solar_radiation_mj_m2_per_hour": era5["surface_solar_radiation_mj_m2_per_hour"],
                "era5_hour_count": era5["hour_count"],
                "era5_source_url": era5["source_url"],
                **sentinel_values,
            }
        )
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description="Annual source-backed Earth-observation analysis")
    parser.add_argument("--config", default=str(ROOT / "config" / "dc_clusters.json"))
    parser.add_argument("--cluster-id", default="mum_rabale_01")
    parser.add_argument("--start-year", type=int, default=2017)
    parser.add_argument("--end-year", type=int, default=2024)
    parser.add_argument("--output-dir", default=str(ROOT / "data" / "processed"))
    parser.add_argument("--provenance-dir", default=str(ROOT / "data" / "raw"))
    parser.add_argument("--ee-project", default=None)
    args = parser.parse_args()

    if not init_gee(project_id=args.ee_project):
        logger.error("No source data were written because Earth Engine could not be initialized.")
        sys.exit(2)

    with open(args.config, "r", encoding="utf-8") as file_handle:
        clusters = json.load(file_handle).get("clusters", [])
    cluster = next((candidate for candidate in clusters if candidate["id"] == args.cluster_id), None)
    if not cluster:
        logger.error("Study site '%s' not found", args.cluster_id)
        sys.exit(2)

    try:
        records = run_temporal_analysis(cluster, args.start_year, args.end_year)
    except SourceDataUnavailable as exc:
        logger.error("No partial output was written: %s", exc)
        sys.exit(2)

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    provenance_dir = Path(args.provenance_dir)
    provenance_dir.mkdir(parents=True, exist_ok=True)
    provenance_path = provenance_dir / f"source_manifest_{args.cluster_id}_{args.start_year}_{args.end_year}.json"
    with open(provenance_path, "w", encoding="utf-8") as file_handle:
        json.dump(
            {
                "schema_version": "2.0",
                "purpose": "Annual observation-level provenance",
                "records": records,
            },
            file_handle,
            indent=2,
        )

    csv_records = []
    for record in records:
        csv_record = {key: value for key, value in record.items() if not key.endswith("_observation_manifest")}
        csv_record["source_manifest"] = str(provenance_path.relative_to(ROOT))
        csv_records.append(csv_record)
    output_path = output_dir / f"temporal_{args.cluster_id}_{args.start_year}_{args.end_year}.csv"
    with open(output_path, "w", encoding="utf-8", newline="") as file_handle:
        writer = csv.DictWriter(file_handle, fieldnames=list(csv_records[0]))
        writer.writeheader()
        writer.writerows(csv_records)
    logger.info("Exported %s annual source-backed records to %s", len(csv_records), output_path)


if __name__ == "__main__":
    main()
