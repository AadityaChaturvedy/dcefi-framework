#!/usr/bin/env python3
"""CLI Data Ingestion & Indicator Extraction Runner for Indian Data Centres."""

import argparse
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.ingestion import SourceDataUnavailable, extract_cluster_features, init_gee

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("run_ingestion")


def main():
    parser = argparse.ArgumentParser(description="Multi-Source Data Ingestion for Indian Data Centres")
    parser.add_argument("--config", default=str(ROOT / "config" / "dc_clusters.json"), help="Path to cluster JSON configuration")
    parser.add_argument("--cluster-id", default="all", help="Specific cluster ID to process, or 'all'")
    parser.add_argument("--start-date", default="2023-01-01", help="Start date YYYY-MM-DD")
    parser.add_argument("--end-date", default="2023-12-31", help="End date YYYY-MM-DD")
    parser.add_argument("--output-dir", default=str(ROOT / "data" / "processed"), help="Directory to save extracted records")
    parser.add_argument("--provenance-dir", default=str(ROOT / "data" / "raw"), help="Directory to save source manifests")
    parser.add_argument("--ee-project", default=None, help="Google Cloud Project ID for Earth Engine auth")

    args = parser.parse_args()
    if not init_gee(project_id=args.ee_project):
        logger.error("No source data were written because Earth Engine could not be initialized.")
        sys.exit(2)

    with open(args.config, "r", encoding="utf-8") as f:
        clusters = json.load(f).get("clusters", [])

    if args.cluster_id != "all":
        clusters = [c for c in clusters if c["id"] == args.cluster_id]

    if not clusters:
        logger.error("No study sites matched the request; no source data were written.")
        sys.exit(2)

    logger.info("Ingesting source-backed observations for %s study site(s)...", len(clusters))
    try:
        results = [extract_cluster_features(c, args.start_date, args.end_date) for c in clusters]
    except SourceDataUnavailable as exc:
        logger.error("No partial output was written: %s", exc)
        sys.exit(2)

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    provenance_dir = Path(args.provenance_dir)
    provenance_dir.mkdir(parents=True, exist_ok=True)
    provenance_path = provenance_dir / f"source_manifest_{args.start_date}_{args.end_date}.json"
    with open(provenance_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "schema_version": "2.0",
                "purpose": "Observation-level provenance for source-backed DCEFI outputs",
                "results": results,
            },
            f,
            indent=2,
        )

    flat_records = []
    for result in results:
        landsat = result["landsat"]
        sentinel = result["sentinel_2"]
        era5 = result["era5_land"]
        flat_records.append(
            {
                "study_site_id": result["study_site_id"],
                "study_site_label": result["study_site_label"],
                "latitude": result["latitude"],
                "longitude": result["longitude"],
                "core_radius_m": result["core_radius_m"],
                "baseline_ring_inner_m": result["baseline_ring_inner_m"],
                "baseline_ring_outer_m": result["baseline_ring_outer_m"],
                "temporal_window_start": result["temporal_window_start"],
                "temporal_window_end": result["temporal_window_end"],
                "retrieved_at_utc": result["retrieved_at_utc"],
                "core_lst_c": landsat["core_lst_c"],
                "baseline_lst_c": landsat["baseline_lst_c"],
                "delta_lst_c": landsat["delta_lst_c"],
                "lst_uncertainty_mean_k": landsat["lst_uncertainty_mean_k"],
                "landsat_valid_scene_count": landsat["valid_scene_count"],
                "landsat_source_url": landsat["source_url"],
                "ndvi_core": sentinel["ndvi_core"],
                "ndvi_baseline": sentinel["ndvi_baseline"],
                "delta_ndvi": sentinel["delta_ndvi"],
                "ndwi_core": sentinel["ndwi_core"],
                "ndbi_core": sentinel["ndbi_core"],
                "sentinel_valid_scene_count": sentinel["valid_scene_count"],
                "sentinel_source_url": sentinel["source_url"],
                "ambient_temp_2m_c": era5["ambient_temp_2m_c"],
                "surface_solar_radiation_mj_m2_per_hour": era5["surface_solar_radiation_mj_m2_per_hour"],
                "era5_hour_count": era5["hour_count"],
                "era5_source_url": era5["source_url"],
                "source_manifest": str(provenance_path.relative_to(ROOT)),
            }
        )

    with open(out_dir / "dc_ingested_features.json", "w", encoding="utf-8") as f:
        json.dump({"schema_version": "2.0", "results": results}, f, indent=2)

    import csv
    with open(out_dir / "dc_ingested_features.csv", "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(flat_records[0]))
        writer.writeheader()
        writer.writerows(flat_records)
    logger.info("Ingestion complete. Exported %s source-backed records to %s", len(results), out_dir)


if __name__ == "__main__":
    main()
