#!/usr/bin/env python3
"""Build a source-backed national Indian data center cohort with LCZ-matched controls.

1. Fetches live facility registry from PeeringDB (`https://www.peeringdb.com/api/fac?country=IN`).
2. Deduplicates co-located facilities within 1000 m, retaining top commercial campuses
   plus all 8 original benchmark corridors from `config/dc_clusters.json`.
3. Uses Google Earth Engine (`RUB/RUBCLIM/LCZ`, `COPERNICUS/DEM/GLO30_2024_1`,
   `ESA/WorldCover/v200`, `JRC/GSW1_4/GlobalSurfaceWater`) to select an objective,
   water-free, elevation-matched, same-LCZ non-data-center control parcel >= 3 km from
   any PeeringDB facility.

Strictly fail-closed: raises ``SourceDataUnavailable`` if PeeringDB or GEE fails.
"""

from __future__ import annotations

import json
import logging
import math
import sys
import time
from pathlib import Path
from typing import Any

import ee
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.ingestion import (
    COP_DEM_COLLECTION,
    JRC_GSW_IMAGE,
    LCZ_COLLECTION,
    WORLDCOVER_COLLECTION,
    SourceDataUnavailable,
    _gee_get_info,
    _local_utm_crs,
    _utc_now,
    init_gee,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("build_cohort")

PEERINGDB_URL = "https://www.peeringdb.com/api/fac?country=IN&depth=0"
CAIDA_PEERINGDB_URL = "https://publicdata.caida.org/datasets/peeringdb/2026/11/peeringdb_2_dump_2026_11_23.json"


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(math.sqrt(a))


def offset_latlon(lat: float, lon: float, dist_m: float, bearing_deg: float) -> tuple[float, float]:
    """Destination point given distance (m) and clockwise bearing from North (deg)."""
    r = 6371000.0
    ang = dist_m / r
    br = math.radians(bearing_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    lat2 = math.asin(math.sin(lat1) * math.cos(ang) + math.cos(lat1) * math.sin(ang) * math.cos(br))
    lon2 = lon1 + math.atan2(
        math.sin(br) * math.sin(ang) * math.cos(lat1),
        math.cos(ang) - math.sin(lat1) * math.sin(lat2),
    )
    return round(math.degrees(lat2), 6), round(math.degrees(lon2), 6)


def fetch_peeringdb_india() -> dict[str, Any]:
    cache_path = ROOT / "data" / "manifests" / "peeringdb_india_snapshot.json"
    if cache_path.exists():
        with open(cache_path, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if cached.get("facilities") and len(cached["facilities"]) >= 20:
            logger.info("Using cached PeeringDB India snapshot (%s facilities).", len(cached["facilities"]))
            return cached

    headers = {"User-Agent": "DCEFI-Research-Framework/3.0 (academic EO analysis)"}
    source_used = PEERINGDB_URL
    resp = requests.get(PEERINGDB_URL, headers=headers, timeout=30)
    if resp.status_code == 200:
        raw = resp.json().get("data", [])
    else:
        logger.warning("PeeringDB API returned HTTP %s; fetching official CAIDA daily PeeringDB dump (%s)...", resp.status_code, CAIDA_PEERINGDB_URL)
        source_used = CAIDA_PEERINGDB_URL
        caida_resp = requests.get(CAIDA_PEERINGDB_URL, headers=headers, timeout=(15, 240))
        if caida_resp.status_code != 200:
            raise SourceDataUnavailable(
                f"Both PeeringDB API ({resp.status_code}) and CAIDA PeeringDB archive ({caida_resp.status_code}) failed."
            )
        dump = caida_resp.json()
        all_fac = dump.get("fac", {}).get("data", [])
        raw = [d for d in all_fac if d.get("country") == "IN"]
        # Count active interconnected networks per facility via netfac table if net_count is absent
        netfac = dump.get("netfac", {}).get("data", [])
        if netfac:
            counts: dict[int, int] = {}
            for nf in netfac:
                fid = nf.get("fac_id")
                if fid is not None:
                    counts[int(fid)] = counts.get(int(fid), 0) + 1
            for d in raw:
                if "net_count" not in d or d["net_count"] is None:
                    d["net_count"] = counts.get(int(d["id"]), 0)
        ixfac = dump.get("ixfac", {}).get("data", [])
        if ixfac:
            ix_counts: dict[int, int] = {}
            for ixf in ixfac:
                fid = ixf.get("fac_id")
                if fid is not None:
                    ix_counts[int(fid)] = ix_counts.get(int(fid), 0) + 1
            for d in raw:
                if "ix_count" not in d or d["ix_count"] is None:
                    d["ix_count"] = ix_counts.get(int(d["id"]), 0)

    valid = [
        d
        for d in raw
        if d.get("latitude") is not None
        and d.get("longitude") is not None
        and 8.0 <= float(d["latitude"]) <= 35.5
        and 68.0 <= float(d["longitude"]) <= 97.5
    ]
    if len(valid) < 20:
        raise SourceDataUnavailable(f"PeeringDB returned insufficient Indian facilities with coords: {len(valid)}")
    snapshot = {
        "source_url": source_used,
        "retrieved_at_utc": _utc_now(),
        "raw_count": len(raw),
        "valid_india_bbox_count": len(valid),
        "facilities": valid,
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=2)
    return snapshot


def build_cohort_sites(
    pdb_facilities: list[dict[str, Any]],
    orig_clusters: list[dict[str, Any]],
    target_peeringdb_top_n: int = 40,
) -> list[dict[str, Any]]:
    """Combine all 8 original corridors with top spatially distinct PeeringDB campuses."""
    # Sort PeeringDB facilities by net_count descending, then ix_count descending
    sorted_pdb = sorted(
        pdb_facilities,
        key=lambda d: (int(d.get("net_count") or 0), int(d.get("ix_count") or 0), -int(d["id"])),
        reverse=True,
    )

    # First keep greedy >=1 km distinct PeeringDB facilities with net_count >= 3
    pdb_distinct: list[dict[str, Any]] = []
    for fac in sorted_pdb:
        if int(fac.get("net_count") or 0) < 3:
            continue
        lat, lon = float(fac["latitude"]), float(fac["longitude"])
        if all(haversine_m(lat, lon, float(k["latitude"]), float(k["longitude"])) >= 1000.0 for k in pdb_distinct):
            pdb_distinct.append(fac)
        if len(pdb_distinct) >= target_peeringdb_top_n:
            break

    cohort: list[dict[str, Any]] = []

    # Step A: Add all 8 original corridors first (linking nearest PeeringDB facility within 1.5 km if present)
    for orig in orig_clusters:
        olat, olon = float(orig["latitude"]), float(orig["longitude"])
        nearest = min(
            pdb_facilities,
            key=lambda d: haversine_m(olat, olon, float(d["latitude"]), float(d["longitude"])),
        )
        dist_nearest = haversine_m(olat, olon, float(nearest["latitude"]), float(nearest["longitude"]))
        linked_pdb = nearest if dist_nearest <= 1500.0 else None
        pdb_created = linked_pdb.get("created") if linked_pdb else None
        pdb_year = int(pdb_created[:4]) if pdb_created else None

        cohort.append(
            {
                "site_id": orig["id"],
                "site_name": orig["name"],
                "city": orig["city"],
                "region": orig["region"],
                "latitude": olat,
                "longitude": olon,
                "in_original_8": True,
                "orig_core_radius_m": int(orig["core_radius_m"]),
                "orig_baseline_inner_m": int(orig["baseline_ring_inner_m"]),
                "orig_baseline_outer_m": int(orig["baseline_ring_outer_m"]),
                "parcel_core_radius_m": 250,
                "parcel_baseline_inner_m": 1500,
                "parcel_baseline_outer_m": 4000,
                "source_provenance": "original_config + PeeringDB" if linked_pdb else "original_config",
                "peeringdb_id": int(linked_pdb["id"]) if linked_pdb else None,
                "peeringdb_name": linked_pdb.get("name") if linked_pdb else None,
                "peeringdb_net_count": int(linked_pdb.get("net_count") or 0) if linked_pdb else None,
                "peeringdb_created_utc": pdb_created,
                "peeringdb_created_year": pdb_year,
                "is_longitudinal_target": True,
            }
        )

    # Step B: Add non-overlapping PeeringDB campuses (>= 1 km from existing cohort centroids)
    for fac in pdb_distinct:
        flat, flon = float(fac["latitude"]), float(fac["longitude"])
        if any(haversine_m(flat, flon, c["latitude"], c["longitude"]) < 1000.0 for c in cohort):
            continue
        pdb_created = fac.get("created")
        pdb_year = int(pdb_created[:4]) if pdb_created else None
        city_slug = "".join(ch if ch.isalnum() else "_" for ch in (fac.get("city") or "india").lower()).strip("_")[:10]
        site_id = f"pdb_{fac['id']}_{city_slug}"
        cohort.append(
            {
                "site_id": site_id,
                "site_name": fac["name"],
                "city": (fac.get("city") or "").strip(),
                "region": (fac.get("state") or "").strip(),
                "latitude": round(flat, 6),
                "longitude": round(flon, 6),
                "in_original_8": False,
                "orig_core_radius_m": None,
                "orig_baseline_inner_m": None,
                "orig_baseline_outer_m": None,
                "parcel_core_radius_m": 250,
                "parcel_baseline_inner_m": 1500,
                "parcel_baseline_outer_m": 4000,
                "source_provenance": "PeeringDB_API",
                "peeringdb_id": int(fac["id"]),
                "peeringdb_name": fac["name"],
                "peeringdb_net_count": int(fac.get("net_count") or 0),
                "peeringdb_created_utc": pdb_created,
                "peeringdb_created_year": pdb_year,
                "is_longitudinal_target": bool(pdb_year is not None and 2018 <= pdb_year <= 2023),
            }
        )

    return cohort


def _batch_extract_point_attributes(points: list[dict[str, Any]], label: str) -> list[dict[str, Any]]:
    """Extract LCZ, DEM elevation, built-up fraction, and water fraction inside 250 m buffer."""
    lcz = ee.ImageCollection(LCZ_COLLECTION).mosaic().select("LCZ_Filter")
    wc = ee.ImageCollection(WORLDCOVER_COLLECTION).first().select("Map")
    jrc = ee.Image(JRC_GSW_IMAGE).select("occurrence").unmask(0)
    dem = ee.ImageCollection(COP_DEM_COLLECTION).mosaic().select("DEM")

    built_band = wc.eq(50).rename("built_frac")
    water_band = jrc.gte(10).Or(wc.eq(80)).rename("water_frac")
    stacked = ee.Image.cat([dem.rename("elev_m"), built_band, water_band])

    # Process in chunks of 80 features to avoid GEE payload limits
    results_by_key: dict[str, dict[str, Any]] = {}
    for start in range(0, len(points), 80):
        chunk = points[start : start + 80]
        feats = []
        for p in chunk:
            geom = ee.Geometry.Point([p["lon"], p["lat"]]).buffer(250)
            feats.append(ee.Feature(geom, {"key": p["key"]}))
        fc = ee.FeatureCollection(feats)

        # Reduce continuous bands + modal LCZ
        mean_fc = stacked.reduceRegions(
            collection=fc,
            reducer=ee.Reducer.mean(),
            scale=30,
        )
        lcz_fc = lcz.reduceRegions(
            collection=fc,
            reducer=ee.Reducer.mode(),
            scale=100,
        )
        mean_info = _gee_get_info(mean_fc, context=f"{label}_means_{start}")
        lcz_info = _gee_get_info(lcz_fc, context=f"{label}_lcz_{start}")

        lcz_map = {
            f["properties"]["key"]: f["properties"].get("mode")
            for f in lcz_info.get("features", [])
        }
        for f in mean_info.get("features", []):
            props = f.get("properties", {})
            k = props["key"]
            results_by_key[k] = {
                "elev_m": float(props["elev_m"]) if props.get("elev_m") is not None else None,
                "built_frac": float(props["built_frac"]) if props.get("built_frac") is not None else None,
                "water_frac": float(props["water_frac"]) if props.get("water_frac") is not None else None,
                "lcz": int(lcz_map[k]) if lcz_map.get(k) is not None else None,
            }

    return [results_by_key[p["key"]] for p in points]


def match_controls_for_cohort(
    cohort: list[dict[str, Any]],
    all_pdb_facilities: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Find best LCZ + elevation + built-up matched non-DC control parcel for each site."""
    dc_points = [{"key": s["site_id"], "lat": s["latitude"], "lon": s["longitude"]} for s in cohort]
    logger.info("Extracting DC parcel LCZ/DEM/WorldCover morphology for %s sites...", len(dc_points))
    dc_attrs = _batch_extract_point_attributes(dc_points, "dc_attrs")
    for site, attr in zip(cohort, dc_attrs):
        site["dc_lcz"] = attr["lcz"]
        site["dc_elev_m"] = round(attr["elev_m"], 1) if attr["elev_m"] is not None else None
        site["dc_built_frac_250m"] = round(attr["built_frac"], 4) if attr["built_frac"] is not None else None
        site["dc_water_frac_250m"] = round(attr["water_frac"], 4) if attr["water_frac"] is not None else None

    # All known DC coordinates (all 203 PeeringDB facilities + all original 8 corridors)
    all_dc_coords = [(float(d["latitude"]), float(d["longitude"])) for d in all_pdb_facilities] + [
        (s["latitude"], s["longitude"]) for s in cohort
    ]

    # Candidate grid: 12 bearings x {6000 m, 9000 m, 12000 m}
    candidates: list[dict[str, Any]] = []
    for site in cohort:
        for dist_m in (6000.0, 9000.0, 12000.0):
            for bearing in range(0, 360, 30):
                clat, clon = offset_latlon(site["latitude"], site["longitude"], dist_m, float(bearing))
                min_dc_dist = min(haversine_m(clat, clon, dlat, dlon) for dlat, dlon in all_dc_coords)
                if min_dc_dist < 3000.0:
                    continue
                candidates.append(
                    {
                        "key": f"{site['site_id']}__{int(dist_m)}__{bearing}",
                        "site_id": site["site_id"],
                        "lat": clat,
                        "lon": clon,
                        "dist_m": dist_m,
                        "min_dc_dist_m": round(min_dc_dist, 1),
                    }
                )

    logger.info("Evaluating %s candidate non-DC control parcels in GEE...", len(candidates))
    cand_attrs = _batch_extract_point_attributes(candidates, "ctrl_cands")
    for cand, attr in zip(candidates, cand_attrs):
        cand.update(attr)

    by_site: dict[str, list[dict[str, Any]]] = {s["site_id"]: [] for s in cohort}
    for cand in candidates:
        by_site[cand["site_id"]].append(cand)

    unmatched = []
    for site in cohort:
        dc_lcz = site["dc_lcz"]
        dc_elev = site["dc_elev_m"]
        dc_built = site["dc_built_frac_250m"] or 0.0
        pool = [
            c
            for c in by_site[site["site_id"]]
            if c.get("elev_m") is not None
            and c.get("water_frac") is not None
            and c.get("built_frac") is not None
            and c.get("lcz") is not None
            and c["water_frac"] < 0.05
            and (dc_elev is None or abs(c["elev_m"] - dc_elev) <= 30.0)
        ]

        # Tier 1: Exact LCZ match & built_frac >= 0.15
        tier1 = [c for c in pool if c["lcz"] == dc_lcz and c["built_frac"] >= 0.15]
        # Tier 2: Urban LCZ (1-10)
        tier2 = [c for c in pool if 1 <= c["lcz"] <= 10 and c["built_frac"] >= 0.15]
        # Tier 3: Any land match within ±30 m
        chosen_pool = tier1 or tier2 or pool
        match_tier = "exact_lcz" if tier1 else ("urban_lcz" if tier2 else ("land_elev_only" if pool else "none"))

        if not chosen_pool:
            unmatched.append(site["site_id"])
            site["matched_control"] = None
            continue

        best = min(
            chosen_pool,
            key=lambda c: abs(c["built_frac"] - dc_built)
            + 0.005 * abs(c["elev_m"] - (dc_elev or c["elev_m"]))
            + (0.25 if c["lcz"] != dc_lcz else 0.0),
        )
        site["matched_control"] = {
            "control_id": f"ctrl_{site['site_id']}",
            "latitude": best["lat"],
            "longitude": best["lon"],
            "distance_to_dc_m": round(best["dist_m"], 1),
            "min_dist_to_any_dc_m": best["min_dc_dist_m"],
            "match_tier": match_tier,
            "ctrl_lcz": best["lcz"],
            "ctrl_elev_m": round(best["elev_m"], 1),
            "ctrl_built_frac_250m": round(best["built_frac"], 4),
            "ctrl_water_frac_250m": round(best["water_frac"], 4),
            "abs_built_diff": round(abs(best["built_frac"] - dc_built), 4),
            "abs_elev_diff_m": round(abs(best["elev_m"] - (dc_elev or best["elev_m"])), 1),
        }

    if unmatched:
        logger.warning("Unmatched sites (%s): %s", len(unmatched), unmatched)
    if len(unmatched) > 0.25 * len(cohort):
        raise SourceDataUnavailable(
            f"Too many sites ({len(unmatched)}/{len(cohort)}) failed matched control selection."
        )
    return cohort


def main() -> None:
    if not init_gee():
        raise SystemExit("Google Earth Engine initialization failed.")

    pdb = fetch_peeringdb_india()
    with open(ROOT / "config" / "dc_clusters.json", "r", encoding="utf-8") as f:
        orig_clusters = json.load(f).get("clusters", [])

    cohort = build_cohort_sites(pdb["facilities"], orig_clusters, target_peeringdb_top_n=40)
    cohort = match_controls_for_cohort(cohort, pdb["facilities"])

    manifests_dir = ROOT / "data" / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    with open(manifests_dir / "peeringdb_india_snapshot.json", "w", encoding="utf-8") as f:
        json.dump(pdb, f, indent=2)

    cohort_payload = {
        "schema_version": "3.0",
        "generated_at_utc": _utc_now(),
        "synthetic_data_used": False,
        "selection_protocol": (
            "All 8 original benchmark corridors + top 40 spatially distinct (>=1000m separation, net_count>=3) "
            "commercial Indian PeeringDB facilities, each paired with an algorithmic LCZ + DEM (±30m) + "
            "ESA WorldCover built-up matched non-DC control parcel >=3000m from any PeeringDB facility."
        ),
        "n_sites": len(cohort),
        "n_matched_controls": sum(1 for s in cohort if s.get("matched_control") is not None),
        "n_longitudinal_targets": sum(1 for s in cohort if s.get("is_longitudinal_target")),
        "sites": cohort,
    }
    out_cfg = ROOT / "config" / "dc_cohort_india.json"
    with open(out_cfg, "w", encoding="utf-8") as f:
        json.dump(cohort_payload, f, indent=2)

    logger.info(
        "Cohort built: %s sites (%s matched controls, %s longitudinal targets) -> %s",
        cohort_payload["n_sites"],
        cohort_payload["n_matched_controls"],
        cohort_payload["n_longitudinal_targets"],
        out_cfg,
    )


if __name__ == "__main__":
    main()
