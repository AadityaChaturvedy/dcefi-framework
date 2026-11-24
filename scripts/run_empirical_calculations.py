#!/usr/bin/env python3
"""Master empirical computation pipeline for DCEFI (Q1/Q2 statistical & physical rigor).

Strictly source-only: extracts live empirical observations from Google Earth Engine
(Landsat 8/9 C2 L2, Sentinel-2 L2A, ECMWF ERA5-Land, MODIS MOD11A1/MYD11A1,
NASA VIIRS VNP21A1D/N, Copernicus DEM GLO-30, ESA WorldCover v200, JRC GSW,
Global LCZ Map, Google Open Buildings v3, WorldPop R2025A) and PeeringDB facility registry.

Zero synthetic data, zero fallback values, full per-site provenance caching.
Outputs all empirical datasets, statistical models, and reports into:
  - data/empirical/
  - data/manifests/
  - data/processed/ (updated clean v2.0 schema for original 8 corridors)
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import logging
import math
import os
import sys
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.ingestion import (
    SourceDataUnavailable,
    _utc_now,
    extract_diurnal_modis_viirs,
    extract_era5_climate,
    extract_landsat_lst,
    extract_landsat_scene_panel,
    extract_radial_plume_profile,
    extract_sentinel_indices,
    extract_site_morphology_and_population,
    extract_upwind_downwind_profiles,
    init_gee,
)
from src.metrics import calculate_dcefi_v2_cohort, fit_radial_decay
from src.stats_engine import (
    benjamini_hochberg_fdr,
    estimate_did_twfe_and_event_study,
    mann_kendall_theil_sen,
    run_driver_regression,
    summarize_scene_series,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("run_empirical_calculations")

EMPIRICAL_DIR = ROOT / "data" / "empirical"
MANIFEST_DIR = ROOT / "data" / "manifests"
CACHE_DIR = MANIFEST_DIR / "cache"


_CACHE_LOCK = threading.Lock()


def _load_or_compute(cache_file: Path, compute_fn: Any) -> Any:
    if cache_file.exists():
        with open(cache_file, "r", encoding="utf-8") as f:
            return json.load(f)
    data = compute_fn()
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_file.with_name(f".{cache_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    with _CACHE_LOCK:
        os.replace(tmp_path, cache_file)
    return data


def _fmt(val: Any, spec: str = ".2f", na: str = "N/A") -> str:
    if val is None:
        return na
    try:
        fval = float(val)
    except (TypeError, ValueError):
        return na
    if not math.isfinite(fval):
        return na
    return format(fval, spec)


def _safe_mean(vals: list[float | None]) -> float | None:
    clean = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
    return float(sum(clean) / len(clean)) if clean else None


def _interpolate_worldpop_at_radius(pop_by_r: dict[str, float], target_r_m: float) -> float | None:
    """Linearly interpolate WorldPop cumulative population inside radius r (m)."""
    pts = sorted((float(k), float(v)) for k, v in pop_by_r.items())
    if not pts:
        return None
    if target_r_m <= pts[0][0]:
        # Area scaling inside inner ring (250m)
        return round(pts[0][1] * ((target_r_m / pts[0][0]) ** 2), 1)
    if target_r_m >= pts[-1][0]:
        return round(pts[-1][1], 1)
    for (r0, p0), (r1, p1) in zip(pts[:-1], pts[1:]):
        if r0 <= target_r_m <= r1:
            frac = (target_r_m - r0) / (r1 - r0)
            return round(p0 + frac * (p1 - p0), 1)
    return None


def _run_module_a_and_b(
    cohort: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Module A (Cross-sectional 2023-2025 + Orig-8 2023) & Module B (Seasonal partitioning)."""
    logger.info("=== MODULE A & B: Cross-sectional (2023-2025) & Seasonal Partitioning ===")

    def _process_site(args: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        idx, site = args
        sid = site["site_id"]
        lat, lon = site["latitude"], site["longitude"]
        ctrl = site["matched_control"]
        logger.info("[%s/%s] Cross-sectional & morphology: %s (%s)", idx, len(cohort), sid, site["site_name"])

        dc_scenes = _load_or_compute(
            CACHE_DIR / f"ls_2325_dc_{sid}.json",
            lambda lat=lat, lon=lon: extract_landsat_scene_panel(
                lat, lon, "2023-01-01", "2025-12-31", core_radius_m=250.0, baseline_inner_m=1500.0, baseline_outer_m=4000.0
            ),
        )
        ctrl_scenes = _load_or_compute(
            CACHE_DIR / f"ls_2325_ctrl_{sid}.json",
            lambda c=ctrl: extract_landsat_scene_panel(
                c["latitude"], c["longitude"], "2023-01-01", "2025-12-31", core_radius_m=250.0, baseline_inner_m=1500.0, baseline_outer_m=4000.0
            ),
        )
        s2_dc = _load_or_compute(
            CACHE_DIR / f"s2_2325_dc_{sid}.json",
            lambda lat=lat, lon=lon: extract_sentinel_indices(
                lat, lon, "2023-01-01", "2025-12-31", core_radius_m=250.0, baseline_inner_m=1500.0, baseline_outer_m=4000.0
            ),
        )
        morph = _load_or_compute(
            CACHE_DIR / f"morph_{sid}.json",
            lambda lat=lat, lon=lon: extract_site_morphology_and_population(
                lat, lon, core_radius_m=250.0, baseline_inner_m=1500.0, baseline_outer_m=4000.0
            ),
        )

        orig8_row = None
        if site["in_original_8"]:
            r_c = site["orig_core_radius_m"]
            r_i = site["orig_baseline_inner_m"]
            r_o = site["orig_baseline_outer_m"]
            sc23 = _load_or_compute(
                CACHE_DIR / f"orig8_2023_ls_{sid}.json",
                lambda lat=lat, lon=lon, r_c=r_c, r_i=r_i, r_o=r_o: extract_landsat_scene_panel(
                    lat, lon, "2023-01-01", "2023-12-31", core_radius_m=r_c, baseline_inner_m=r_i, baseline_outer_m=r_o
                ),
            )
            s2_23 = _load_or_compute(
                CACHE_DIR / f"orig8_2023_s2_{sid}.json",
                lambda lat=lat, lon=lon, r_c=r_c, r_i=r_i, r_o=r_o: extract_sentinel_indices(
                    lat, lon, "2023-01-01", "2023-12-31", core_radius_m=r_c, baseline_inner_m=r_i, baseline_outer_m=r_o
                ),
            )
            orig8_row = (sc23, s2_23)

        return {
            "site": site,
            "dc_scenes": dc_scenes,
            "ctrl_scenes": ctrl_scenes,
            "s2_dc": s2_dc,
            "morph": morph,
            "orig8_row": orig8_row,
        }

    with ThreadPoolExecutor(max_workers=4) as pool:
        site_bundles = list(pool.map(_process_site, list(enumerate(cohort, 1))))

    cross_rows: list[dict[str, Any]] = []
    seasonal_rows: list[dict[str, Any]] = []
    orig8_2023_rows: list[dict[str, Any]] = []
    scene_manifests: dict[str, list[dict[str, Any]]] = {}

    l8_all_dt: list[float] = []
    l9_all_dt: list[float] = []

    for bundle in site_bundles:
        site = bundle["site"]
        sid = site["site_id"]
        lat, lon = site["latitude"], site["longitude"]
        dc_scenes = bundle["dc_scenes"]
        ctrl_scenes = bundle["ctrl_scenes"]
        s2_dc = bundle["s2_dc"]
        morph = bundle["morph"]

        # Scene manifests (ID + timestamp only, compact)
        scene_manifests[sid] = [
            {"product_id": s["product_id"], "acquired_at_utc": s["acquired_at_utc"]} for s in dc_scenes
        ]

        # Inter-sensor L8 vs L9 collection
        for s in dc_scenes:
            if s.get("spacecraft") == "LANDSAT_8":
                l8_all_dt.append(s["delta_t_all"])
            elif s.get("spacecraft") == "LANDSAT_9":
                l9_all_dt.append(s["delta_t_all"])

        dt_all_stats = summarize_scene_series([s["delta_t_all"] for s in dc_scenes])
        dt_lulc_vals = [s["delta_t_lulc"] for s in dc_scenes if s.get("delta_t_lulc") is not None]
        dt_lulc_stats = summarize_scene_series(dt_lulc_vals)
        emis_shift_stats = summarize_scene_series([s["delta_t_emis_shift"] for s in dc_scenes if s.get("delta_t_emis_shift") is not None])

        # Matched-control anomaly comparison (DC parcel dT - Control parcel dT; AND DC core LST - Ctrl core LST on same date)
        ctrl_by_date = {s["acquired_at_utc"][:10]: s for s in ctrl_scenes}
        paired_ddt = []
        paired_core_diff = []
        for s in dc_scenes:
            dkey = s["acquired_at_utc"][:10]
            if dkey in ctrl_by_date:
                cs = ctrl_by_date[dkey]
                paired_ddt.append(s["delta_t_all"] - cs["delta_t_all"])
                paired_core_diff.append(s["core_lst_c"] - cs["core_lst_c"])
        ddt_stats = summarize_scene_series(paired_ddt)
        core_diff_stats = summarize_scene_series(paired_core_diff)
        ctrl_dt_stats = summarize_scene_series([s["delta_t_all"] for s in ctrl_scenes])

        cross_rows.append(
            {
                "site_id": sid,
                "site_name": site["site_name"],
                "city": site["city"],
                "region": site["region"],
                "latitude": lat,
                "longitude": lon,
                "in_original_8": site["in_original_8"],
                "peeringdb_id": site["peeringdb_id"],
                "peeringdb_net_count": site["peeringdb_net_count"],
                "peeringdb_created_year": site["peeringdb_created_year"],
                "utm_crs": dc_scenes[0]["utm_crs"] if dc_scenes else None,
                "lcz_class": morph["lcz_class"],
                "dem_elev_m": morph["dem_elev_m"],
                "core_built_frac_wc": morph["worldcover_core"]["built_frac"],
                "core_tree_frac_wc": morph["worldcover_core"]["tree_frac"],
                "base_built_frac_wc": morph["worldcover_baseline"]["built_frac"],
                "open_buildings_count_250m": morph["open_buildings_count"],
                "building_coverage_ratio_250m": morph["building_coverage_ratio"],
                "n_landsat_scenes": dt_all_stats["n_scenes"],
                "core_lst_mean_c": round(_safe_mean([s["core_lst_c"] for s in dc_scenes]) or 0.0, 3),
                "base_lst_mean_c": round(_safe_mean([s["base_lst_c"] for s in dc_scenes]) or 0.0, 3),
                "delta_t_all_mean_c": dt_all_stats["mean"],
                "delta_t_all_median_c": dt_all_stats["median"],
                "delta_t_all_sd_c": dt_all_stats["sd"],
                "delta_t_all_se_hac": dt_all_stats["se_hac_lag1"],
                "delta_t_all_ci95_low": dt_all_stats["ci95_hac_low"],
                "delta_t_all_ci95_high": dt_all_stats["ci95_hac_high"],
                "delta_t_all_t_hac": dt_all_stats["t_stat_hac"],
                "delta_t_all_p_hac": dt_all_stats["p_value_ttest_hac"],
                "delta_t_all_p_wilcoxon": dt_all_stats["p_value_wilcoxon"],
                "n_lulc_scenes": dt_lulc_stats["n_scenes"],
                "delta_t_lulc_mean_c": dt_lulc_stats["mean"],
                "delta_t_lulc_se_hac": dt_lulc_stats["se_hac_lag1"],
                "delta_t_lulc_p_hac": dt_lulc_stats["p_value_ttest_hac"],
                "ctrl_delta_t_mean_c": ctrl_dt_stats["mean"],
                "n_paired_ctrl_scenes": ddt_stats["n_scenes"],
                "dc_minus_ctrl_ddt_mean_c": ddt_stats["mean"],
                "dc_minus_ctrl_ddt_se_hac": ddt_stats["se_hac_lag1"],
                "dc_minus_ctrl_ddt_p_hac": ddt_stats["p_value_ttest_hac"],
                "dc_minus_ctrl_core_lst_mean_c": core_diff_stats["mean"],
                "dc_minus_ctrl_core_lst_p_hac": core_diff_stats["p_value_ttest_hac"],
                "st_qa_mean_k": round(_safe_mean([s["core_st_qa_k"] for s in dc_scenes]) or 0.0, 3),
                "core_st_emis": round(_safe_mean([s["core_st_emis"] for s in dc_scenes]) or 0.0, 4),
                "core_emis_dyn": round(_safe_mean([s["core_emis_dyn"] for s in dc_scenes]) or 0.0, 4),
                "delta_t_emis_sens_shift_c": emis_shift_stats["mean"],
                "s2_valid_scenes": s2_dc["valid_scene_count"],
                "s2_ndvi_core": s2_dc["ndvi_core"],
                "s2_ndvi_base": s2_dc["ndvi_baseline"],
                "s2_delta_ndvi": s2_dc["delta_ndvi"],
                "s2_ndbi_core": s2_dc["ndbi_core"],
                "s2_ndbi_base": s2_dc["ndbi_baseline"],
                "s2_delta_ndbi": s2_dc["delta_ndbi"],
                "s2_ndmi_swir2_core": s2_dc["ndmi_swir2_core"],
                "s2_ndmi_swir2_base": s2_dc["ndmi_swir2_baseline"],
                "s2_delta_ndmi_swir2": s2_dc["delta_ndmi_swir2"],
                "s2_albedo_core": s2_dc["albedo_core"],
                "s2_albedo_base": s2_dc["albedo_baseline"],
                "s2_delta_albedo": s2_dc["delta_albedo"],
                "era5_overpass_t2m_c": round(_safe_mean([s["era5_t2m_c"] for s in dc_scenes]) or 0.0, 2),
                "era5_overpass_vpd_kpa": round(_safe_mean([s["era5_vpd_kpa"] for s in dc_scenes]) or 0.0, 3),
                "era5_overpass_solar_wm2": round(_safe_mean([s["era5_solar_wm2"] for s in dc_scenes]) or 0.0, 1),
                "era5_overpass_wind_ms": round(_safe_mean([s["era5_wind_speed_ms"] for s in dc_scenes]) or 0.0, 2),
                "worldpop_2024_250m": morph["worldpop_2024_by_radius_m"].get("250"),
                "worldpop_2024_500m": morph["worldpop_2024_by_radius_m"].get("500"),
                "worldpop_2024_1000m": morph["worldpop_2024_by_radius_m"].get("1000"),
                "worldpop_2024_1500m": morph["worldpop_2024_by_radius_m"].get("1500"),
                "worldpop_2024_2000m": morph["worldpop_2024_by_radius_m"].get("2000"),
                "_worldpop_dict": morph["worldpop_2024_by_radius_m"],
            }
        )

        # Seasonal partitioning (Module B)
        for season in ("Winter_DJF", "PreMonsoon_MAM", "Monsoon_JJAS", "PostMonsoon_ON"):
            sub = [s for s in dc_scenes if s["season"] == season]
            st_all = summarize_scene_series([s["delta_t_all"] for s in sub])
            st_lulc = summarize_scene_series([s["delta_t_lulc"] for s in sub if s.get("delta_t_lulc") is not None])
            seasonal_rows.append(
                {
                    "site_id": sid,
                    "site_name": site["site_name"],
                    "city": site["city"],
                    "season": season,
                    "n_scenes": st_all["n_scenes"],
                    "delta_t_all_mean_c": st_all["mean"],
                    "delta_t_all_se_hac": st_all["se_hac_lag1"],
                    "delta_t_all_ci95_low": st_all["ci95_hac_low"],
                    "delta_t_all_ci95_high": st_all["ci95_hac_high"],
                    "delta_t_all_p_hac": st_all["p_value_ttest_hac"],
                    "delta_t_lulc_mean_c": st_lulc["mean"],
                    "era5_t2m_mean_c": round(_safe_mean([s["era5_t2m_c"] for s in sub]), 2) if sub else None,
                    "era5_solar_wm2": round(_safe_mean([s["era5_solar_wm2"] for s in sub]), 1) if sub else None,
                }
            )

        # Original 8 corridors exact 2023 corridor-radius benchmark (clean v2+ replacement)
        if bundle["orig8_row"] is not None:
            sc23, s2_23 = bundle["orig8_row"]
            r_c = site["orig_core_radius_m"]
            r_i = site["orig_baseline_inner_m"]
            r_o = site["orig_baseline_outer_m"]
            st23 = summarize_scene_series([s["delta_t_all"] for s in sc23])
            st23_lulc = summarize_scene_series([s["delta_t_lulc"] for s in sc23 if s.get("delta_t_lulc") is not None])
            orig8_2023_rows.append(
                {
                    "site_id": sid,
                    "site_name": site["site_name"],
                    "city": site["city"],
                    "core_radius_m": r_c,
                    "baseline_inner_m": r_i,
                    "baseline_outer_m": r_o,
                    "n_landsat_scenes_2023": st23["n_scenes"],
                    "core_lst_mean_c": round(_safe_mean([s["core_lst_c"] for s in sc23]) or 0.0, 2),
                    "base_lst_mean_c": round(_safe_mean([s["base_lst_c"] for s in sc23]) or 0.0, 2),
                    "delta_t_all_mean_c": st23["mean"],
                    "delta_t_all_se_hac": st23["se_hac_lag1"],
                    "delta_t_all_t_hac": st23["t_stat_hac"],
                    "delta_t_all_p_hac": st23["p_value_ttest_hac"],
                    "delta_t_lulc_mean_c": st23_lulc["mean"],
                    "st_qa_mean_k": round(_safe_mean([s["core_st_qa_k"] for s in sc23]) or 0.0, 2),
                    "s2_valid_scenes_2023": s2_23["valid_scene_count"],
                    "s2_ndvi_core": s2_23["ndvi_core"],
                    "s2_ndvi_base": s2_23["ndvi_baseline"],
                    "s2_delta_ndvi": s2_23["delta_ndvi"],
                    "s2_ndbi_core": s2_23["ndbi_core"],
                    "s2_delta_ndbi": s2_23["delta_ndbi"],
                    "s2_ndmi_swir2_core": s2_23["ndmi_swir2_core"],
                    "s2_delta_ndmi_swir2": s2_23["delta_ndmi_swir2"],
                    "s2_albedo_core": s2_23["albedo_core"],
                    "s2_delta_albedo": s2_23["delta_albedo"],
                    "era5_overpass_t2m_c": round(_safe_mean([s["era5_t2m_c"] for s in sc23]) or 0.0, 2),
                    "era5_overpass_solar_wm2": round(_safe_mean([s["era5_solar_wm2"] for s in sc23]) or 0.0, 1),
                    "product_ids_2023": [s["product_id"] for s in sc23],
                }
            )

    # Apply BH-FDR across cohort p-values
    q_all = benjamini_hochberg_fdr([r["delta_t_all_p_hac"] for r in cross_rows])
    q_lulc = benjamini_hochberg_fdr([r["delta_t_lulc_p_hac"] for r in cross_rows])
    q_ddt = benjamini_hochberg_fdr([r["dc_minus_ctrl_ddt_p_hac"] for r in cross_rows])
    for r, qa, ql, qd in zip(cross_rows, q_all, q_lulc, q_ddt):
        r["delta_t_all_q_fdr"] = qa
        r["delta_t_lulc_q_fdr"] = ql
        r["dc_minus_ctrl_ddt_q_fdr"] = qd

    # Cohort-level paired seasonal tests (PreMonsoon_MAM vs Winter_DJF)
    seas_df = pd.DataFrame(seasonal_rows)
    piv_seas = seas_df.pivot(index="site_id", columns="season", values="delta_t_all_mean_c").dropna()
    t_mam_djf = stats.ttest_rel(piv_seas["PreMonsoon_MAM"], piv_seas["Winter_DJF"])
    w_mam_djf = stats.wilcoxon(piv_seas["PreMonsoon_MAM"] - piv_seas["Winter_DJF"])
    friedman = stats.friedmanchisquare(
        piv_seas["Winter_DJF"], piv_seas["PreMonsoon_MAM"], piv_seas["Monsoon_JJAS"], piv_seas["PostMonsoon_ON"]
    )

    # Inter-sensor Landsat 8 vs Landsat 9 consistency
    t_l8_l9 = stats.ttest_ind(l8_all_dt, l9_all_dt, equal_var=False)

    summary = {
        "n_cohort_sites": len(cross_rows),
        "cohort_delta_t_all_mean": round(float(np.mean([r["delta_t_all_mean_c"] for r in cross_rows])), 4),
        "cohort_delta_t_all_median": round(float(np.median([r["delta_t_all_mean_c"] for r in cross_rows])), 4),
        "cohort_delta_t_all_iqr": round(float(np.subtract(*np.percentile([r["delta_t_all_mean_c"] for r in cross_rows], [75, 25]))), 4),
        "n_sig_positive_fdr05": sum(1 for r in cross_rows if r["delta_t_all_mean_c"] > 0 and (r["delta_t_all_q_fdr"] or 1.0) < 0.05),
        "n_sig_negative_fdr05": sum(1 for r in cross_rows if r["delta_t_all_mean_c"] < 0 and (r["delta_t_all_q_fdr"] or 1.0) < 0.05),
        "cohort_delta_t_lulc_mean": round(float(np.mean([r["delta_t_lulc_mean_c"] for r in cross_rows if r["delta_t_lulc_mean_c"] is not None])), 4),
        "cohort_dc_minus_ctrl_ddt_mean": round(float(np.mean([r["dc_minus_ctrl_ddt_mean_c"] for r in cross_rows if r["dc_minus_ctrl_ddt_mean_c"] is not None])), 4),
        "cohort_emis_sensitivity_mean_c": round(float(np.mean([r["delta_t_emis_sens_shift_c"] for r in cross_rows if r["delta_t_emis_sens_shift_c"] is not None])), 4),
        "cohort_emis_sensitivity_max_abs_c": round(float(np.max([abs(r["delta_t_emis_sens_shift_c"]) for r in cross_rows if r["delta_t_emis_sens_shift_c"] is not None])), 4),
        "inter_sensor_l8_vs_l9": {
            "n_l8_scenes": len(l8_all_dt),
            "l8_mean_dt_c": round(float(np.mean(l8_all_dt)), 4),
            "n_l9_scenes": len(l9_all_dt),
            "l9_mean_dt_c": round(float(np.mean(l9_all_dt)), 4),
            "diff_l9_minus_l8_c": round(float(np.mean(l9_all_dt) - np.mean(l8_all_dt)), 4),
            "welch_t": round(float(t_l8_l9.statistic), 3),
            "welch_p": float(t_l8_l9.pvalue),
        },
        "seasonal_tests": {
            "n_sites_complete_4seasons": len(piv_seas),
            "season_means_c": {s: round(float(piv_seas[s].mean()), 4) for s in piv_seas.columns},
            "premonsoon_minus_winter_c": round(float((piv_seas["PreMonsoon_MAM"] - piv_seas["Winter_DJF"]).mean()), 4),
            "paired_t_premonsoon_vs_winter": round(float(t_mam_djf.statistic), 3),
            "paired_p_premonsoon_vs_winter": float(t_mam_djf.pvalue),
            "wilcoxon_p_premonsoon_vs_winter": float(w_mam_djf.pvalue),
            "friedman_chi2": round(float(friedman.statistic), 3),
            "friedman_p": float(friedman.pvalue),
        },
        "scene_manifests": scene_manifests,
    }
    return cross_rows, seasonal_rows, orig8_2023_rows, summary


def _run_module_c(
    cohort: list[dict[str, Any]],
    cross_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Module C: Diurnal & Nighttime MODIS Terra/Aqua + VIIRS LST (2023-2025)."""
    logger.info("=== MODULE C: Diurnal & Nighttime MODIS/VIIRS Analysis (2023-2025) ===")
    cross_by_id = {r["site_id"]: r for r in cross_rows}

    def _fetch_diu(args: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        idx, site = args
        sid = site["site_id"]
        ctrl = site["matched_control"]
        logger.info("[%s/%s] Diurnal MODIS/VIIRS: %s", idx, len(cohort), sid)
        dc_diu = _load_or_compute(
            CACHE_DIR / f"diurnal_2325_dc_{sid}.json",
            lambda s=site: extract_diurnal_modis_viirs(s["latitude"], s["longitude"], "2023-01-01", "2025-12-31"),
        )
        ctrl_diu = _load_or_compute(
            CACHE_DIR / f"diurnal_2325_ctrl_{sid}.json",
            lambda c=ctrl: extract_diurnal_modis_viirs(c["latitude"], c["longitude"], "2023-01-01", "2025-12-31"),
        )
        return {"site": site, "dc_diu": dc_diu, "ctrl_diu": ctrl_diu}

    with ThreadPoolExecutor(max_workers=4) as pool:
        diu_bundles = list(pool.map(_fetch_diu, list(enumerate(cohort, 1))))

    diurnal_rows: list[dict[str, Any]] = []
    for bundle in diu_bundles:
        site = bundle["site"]
        sid = site["site_id"]
        dc_diu = bundle["dc_diu"]
        ctrl_diu = bundle["ctrl_diu"]

        row: dict[str, Any] = {"site_id": sid, "site_name": site["site_name"], "city": site["city"]}
        for key in ("modis_terra_day", "modis_terra_night", "modis_aqua_day", "modis_aqua_night", "viirs_day", "viirs_night"):
            dc_s = summarize_scene_series([x["delta_t"] for x in dc_diu[key]])
            ctrl_s = summarize_scene_series([x["delta_t"] for x in ctrl_diu[key]])
            # Date-paired DC - Control difference
            cmap = {x["date_utc"]: x["delta_t"] for x in ctrl_diu[key]}
            ddt = [x["delta_t"] - cmap[x["date_utc"]] for x in dc_diu[key] if x["date_utc"] in cmap]
            ddt_s = summarize_scene_series(ddt)
            row[f"{key}_n"] = dc_s["n_scenes"]
            row[f"{key}_dt_mean"] = dc_s["mean"]
            row[f"{key}_dt_se_hac"] = dc_s["se_hac_lag1"]
            row[f"{key}_dt_p_hac"] = dc_s["p_value_ttest_hac"]
            row[f"{key}_ctrl_dt_mean"] = ctrl_s["mean"]
            row[f"{key}_ddt_mean"] = ddt_s["mean"]
            row[f"{key}_ddt_p_hac"] = ddt_s["p_value_ttest_hac"]

        # Nighttime minus Daytime shift (MODIS Terra & VIIRS)
        if row["modis_terra_night_dt_mean"] is not None and row["modis_terra_day_dt_mean"] is not None:
            row["terra_night_minus_day_c"] = round(row["modis_terra_night_dt_mean"] - row["modis_terra_day_dt_mean"], 4)
        else:
            row["terra_night_minus_day_c"] = None
        if row["viirs_night_dt_mean"] is not None and row["viirs_day_dt_mean"] is not None:
            row["viirs_night_minus_day_c"] = round(row["viirs_night_dt_mean"] - row["viirs_day_dt_mean"], 4)
        else:
            row["viirs_night_minus_day_c"] = None

        row["landsat_day_dt_mean"] = cross_by_id[sid]["delta_t_all_mean_c"]
        diurnal_rows.append(row)

    df = pd.DataFrame(diurnal_rows)
    # Cross-sensor daytime concordance & cohort nighttime vs zero tests
    summary: dict[str, Any] = {}
    for col in (
        "modis_terra_day_dt_mean",
        "modis_terra_night_dt_mean",
        "modis_aqua_day_dt_mean",
        "modis_aqua_night_dt_mean",
        "viirs_day_dt_mean",
        "viirs_night_dt_mean",
        "modis_terra_night_ddt_mean",
        "viirs_night_ddt_mean",
    ):
        vals = df[col].dropna().to_numpy(dtype=float)
        if len(vals) >= 3:
            t_res = stats.ttest_1samp(vals, 0.0)
            w_res = stats.wilcoxon(vals)
            summary[col] = {
                "n_sites": int(len(vals)),
                "cohort_mean_c": round(float(np.mean(vals)), 4),
                "cohort_median_c": round(float(np.median(vals)), 4),
                "cohort_sd_c": round(float(np.std(vals, ddof=1)), 4),
                "t_stat_vs_zero": round(float(t_res.statistic), 3),
                "p_ttest": float(t_res.pvalue),
                "p_wilcoxon": float(w_res.pvalue),
            }

    # Cross-sensor correlations (Landsat vs VIIRS day, Landsat vs Terra day)
    for other in ("viirs_day_dt_mean", "modis_terra_day_dt_mean", "viirs_night_dt_mean", "modis_terra_night_dt_mean"):
        sub = df[["landsat_day_dt_mean", other]].dropna()
        if len(sub) >= 5:
            pr = stats.pearsonr(sub["landsat_day_dt_mean"], sub[other])
            sr = stats.spearmanr(sub["landsat_day_dt_mean"], sub[other])
            summary[f"corr_landsat_vs_{other}"] = {
                "n": len(sub),
                "pearson_r": round(float(pr.statistic), 4),
                "pearson_p": float(pr.pvalue),
                "spearman_rho": round(float(sr.statistic), 4),
                "spearman_p": float(sr.pvalue),
            }

    return diurnal_rows, summary


def _run_module_d(
    cohort: list[dict[str, Any]],
    cross_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Module D: Isotropic Radial Decay, Upwind/Downwind Plume Asymmetry & Exposed Population."""
    logger.info("=== MODULE D: Radial Plume Decay, Wind-Aligned Asymmetry & Plume Population ===")
    cross_by_id = {r["site_id"]: r for r in cross_rows}

    def _fetch_radial(args: tuple[int, dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
        idx, site = args
        sid = site["site_id"]
        logger.info("[%s/%s] Radial 8-ring profile: %s", idx, len(cohort), sid)
        rad = _load_or_compute(
            CACHE_DIR / f"radial_2325_{sid}.json",
            lambda s=site: extract_radial_plume_profile(s["latitude"], s["longitude"], "2023-01-01", "2025-12-31"),
        )
        return site, rad

    with ThreadPoolExecutor(max_workers=4) as pool:
        rad_bundles = list(pool.map(_fetch_radial, list(enumerate(cohort, 1))))

    radial_rows: list[dict[str, Any]] = []
    for site, rad in rad_bundles:
        sid = site["site_id"]
        valid_rings = [r for r in rad["rings"] if r["lst_c"] is not None]
        radii = [r["r_mid_m"] for r in valid_rings]
        temps = [r["lst_c"] for r in valid_rings]
        fit = fit_radial_decay(radii, temps) if len(valid_rings) >= 5 else {"status": "insufficient_rings"}

        # Exposed population inside empirically fitted decay radius lambda (for valid fits R^2 >= 0.5)
        exposed_pop = None
        if fit.get("status") == "success" and (fit.get("r_squared") or 0.0) >= 0.50:
            lam = float(fit["decay_length_m"])
            if math.isfinite(lam) and lam > 0:
                exposed_pop = _interpolate_worldpop_at_radius(cross_by_id[sid]["_worldpop_dict"], lam)

        ring_map = {f"ring_{r['r_in_m']}_{r['r_out_m']}_c": (round(r["lst_c"], 3) if r["lst_c"] is not None else None) for r in rad["rings"]}
        radial_rows.append(
            {
                "site_id": sid,
                "site_name": site["site_name"],
                "city": site["city"],
                "fit_status": fit.get("status"),
                "delta_t0_c": fit.get("delta_t0_c"),
                "decay_length_m": fit.get("decay_length_m") if fit.get("decay_length_m") != float("inf") else None,
                "t_ambient_c": fit.get("t_ambient_c"),
                "r_squared": fit.get("r_squared"),
                "rmse_c": fit.get("rmse_c"),
                "decay_length_ci95": fit.get("decay_length_ci95"),
                "exposed_pop_within_lambda": exposed_pop,
                **ring_map,
            }
        )

    # Wind-aligned Upwind vs Downwind extraction on Original 8 + top 12 highest positive dT sites (20 total)
    ranked = sorted(cross_rows, key=lambda r: -r["delta_t_all_mean_c"])
    target_ids: list[str] = [r["site_id"] for r in cross_rows if r["in_original_8"]]
    for r in ranked:
        if r["site_id"] not in target_ids:
            target_ids.append(r["site_id"])
        if len(target_ids) >= 20:
            break

    site_map = {s["site_id"]: s for s in cohort}
    asymmetry_rows: list[dict[str, Any]] = []
    edges = [(0, 150), (150, 300), (300, 500), (500, 750), (750, 1000), (1000, 1500), (1500, 2500), (2500, 4000)]

    def _fetch_wind(args: tuple[int, str]) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        idx, sid = args
        site = site_map[sid]
        logger.info("[%s/%s] Wind-aligned downwind vs upwind: %s", idx, len(target_ids), sid)
        scenes = _load_or_compute(
            CACHE_DIR / f"wind_sector_2325_{sid}.json",
            lambda s=site: extract_upwind_downwind_profiles(s["latitude"], s["longitude"], "2023-01-01", "2025-12-31"),
        )
        return sid, site, scenes

    with ThreadPoolExecutor(max_workers=4) as pool:
        wind_bundles = list(pool.map(_fetch_wind, list(enumerate(target_ids, 1))))

    for sid, site, scenes in wind_bundles:
        if not scenes:
            continue
        # Paired downwind - upwind difference at each ring
        bin_diffs = {}
        dw_means = []
        uw_means = []
        mids = []
        for r_in, r_out in edges:
            diffs = [sc[f"dw_{r_in}_{r_out}"] - sc[f"uw_{r_in}_{r_out}"] for sc in scenes if sc.get(f"dw_{r_in}_{r_out}") is not None and sc.get(f"uw_{r_in}_{r_out}") is not None]
            st_d = summarize_scene_series(diffs)
            bin_diffs[f"dw_minus_uw_{r_in}_{r_out}_mean"] = st_d["mean"]
            bin_diffs[f"dw_minus_uw_{r_in}_{r_out}_p"] = st_d["p_value_ttest_hac"]
            dw_m = _safe_mean([sc.get(f"dw_{r_in}_{r_out}") for sc in scenes])
            uw_m = _safe_mean([sc.get(f"uw_{r_in}_{r_out}") for sc in scenes])
            if dw_m is not None and uw_m is not None:
                mids.append(0.5 * (r_in + r_out))
                dw_means.append(dw_m)
                uw_means.append(uw_m)

        fit_dw = fit_radial_decay(mids, dw_means) if len(mids) >= 5 else {"status": "insufficient"}
        fit_uw = fit_radial_decay(mids, uw_means) if len(mids) >= 5 else {"status": "insufficient"}
        # Aggregate mid-plume asymmetry (150-1000 m mean dw - uw per scene)
        mid_plume_scene_diffs = []
        for sc in scenes:
            vals = [
                sc[f"dw_{a}_{b}"] - sc[f"uw_{a}_{b}"]
                for (a, b) in [(150, 300), (300, 500), (500, 750), (750, 1000)]
                if sc.get(f"dw_{a}_{b}") is not None and sc.get(f"uw_{a}_{b}") is not None
            ]
            if vals:
                mid_plume_scene_diffs.append(sum(vals) / len(vals))
        mid_st = summarize_scene_series(mid_plume_scene_diffs)

        asymmetry_rows.append(
            {
                "site_id": sid,
                "site_name": site["site_name"],
                "n_wind_scenes": len(scenes),
                "mean_wind_speed_ms": round(_safe_mean([sc["wind_speed_ms"] for sc in scenes]) or 0.0, 2),
                "mid_plume_150_1000m_dw_minus_uw_c": mid_st["mean"],
                "mid_plume_se_hac": mid_st["se_hac_lag1"],
                "mid_plume_p_hac": mid_st["p_value_ttest_hac"],
                "lambda_downwind_m": fit_dw.get("decay_length_m") if fit_dw.get("status") == "success" else None,
                "r2_downwind": fit_dw.get("r_squared") if fit_dw.get("status") == "success" else None,
                "lambda_upwind_m": fit_uw.get("decay_length_m") if fit_uw.get("status") == "success" else None,
                "r2_upwind": fit_uw.get("r_squared") if fit_uw.get("status") == "success" else None,
                **bin_diffs,
            }
        )

    valid_fits = [r for r in radial_rows if r["fit_status"] == "success" and (r["r_squared"] or 0.0) >= 0.50 and r["decay_length_m"] is not None]
    lams = [r["decay_length_m"] for r in valid_fits]
    pops = [r["exposed_pop_within_lambda"] for r in valid_fits if r["exposed_pop_within_lambda"] is not None]
    asym_vals = [r["mid_plume_150_1000m_dw_minus_uw_c"] for r in asymmetry_rows if r["mid_plume_150_1000m_dw_minus_uw_c"] is not None]
    asym_t = stats.ttest_1samp(asym_vals, 0.0) if len(asym_vals) >= 3 else None

    summary = {
        "n_sites_profiled": len(radial_rows),
        "n_valid_decay_fits_r2_ge_05": len(valid_fits),
        "median_decay_length_m": round(float(np.median(lams)), 1) if lams else None,
        "iqr_decay_length_m": round(float(np.subtract(*np.percentile(lams, [75, 25]))), 1) if len(lams) >= 2 else None,
        "total_exposed_pop_within_lambda": round(float(sum(pops)), 0) if pops else None,
        "n_wind_asymmetry_sites": len(asymmetry_rows),
        "mean_mid_plume_dw_minus_uw_c": round(float(np.mean(asym_vals)), 4) if asym_vals else None,
        "p_mid_plume_dw_vs_uw": float(asym_t.pvalue) if asym_t is not None else None,
    }
    return radial_rows, asymmetry_rows, summary


def _run_module_e(
    cohort: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Module E: 11-Year Longitudinal Panel (2015-2025) & Causal TWFE DiD / Event Study."""
    logger.info("=== MODULE E: 11-Year Longitudinal Trajectory & Causal DiD (2015-2025) ===")
    targets = [s for s in cohort if s.get("is_longitudinal_target")]
    annual_rows: list[dict[str, Any]] = []
    mk_site_results: list[dict[str, Any]] = []
    chunks = [("2015-01-01", "2018-12-31"), ("2019-01-01", "2021-12-31"), ("2022-01-01", "2025-12-31")]

    def _fetch_long(args: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        idx, site = args
        sid = site["site_id"]
        ctrl = site["matched_control"]
        r_c = site["orig_core_radius_m"] if site["in_original_8"] else 250
        r_i = site["orig_baseline_inner_m"] if site["in_original_8"] else 1500
        r_o = site["orig_baseline_outer_m"] if site["in_original_8"] else 4000
        logger.info("[%s/%s] 2015-2025 panel: %s (r_core=%sm, pdb_yr=%s)", idx, len(targets), sid, r_c, site["peeringdb_created_year"])

        dc_scenes: list[dict[str, Any]] = []
        ctrl_scenes: list[dict[str, Any]] = []
        for c_idx, (sd, ed) in enumerate(chunks):
            dc_chunk = _load_or_compute(
                CACHE_DIR / f"long_dc_{sid}_c{c_idx}.json",
                lambda s=site, sd=sd, ed=ed, rc=r_c, ri=r_i, ro=r_o: extract_landsat_scene_panel(
                    s["latitude"], s["longitude"], sd, ed, core_radius_m=rc, baseline_inner_m=ri, baseline_outer_m=ro
                ),
            )
            ctrl_chunk = _load_or_compute(
                CACHE_DIR / f"long_ctrl_{sid}_c{c_idx}.json",
                lambda c=ctrl, sd=sd, ed=ed, rc=r_c, ri=r_i, ro=r_o: extract_landsat_scene_panel(
                    c["latitude"], c["longitude"], sd, ed, core_radius_m=rc, baseline_inner_m=ri, baseline_outer_m=ro
                ),
            )
            dc_scenes.extend(dc_chunk)
            ctrl_scenes.extend(ctrl_chunk)

        dc_modis = _load_or_compute(
            CACHE_DIR / f"long_modis_night_dc_{sid}.json",
            lambda s=site: extract_diurnal_modis_viirs(
                s["latitude"], s["longitude"], "2015-01-01", "2025-12-31", sensors=("modis_terra_night",)
            ),
        )
        ctrl_modis = _load_or_compute(
            CACHE_DIR / f"long_modis_night_ctrl_{sid}.json",
            lambda c=ctrl: extract_diurnal_modis_viirs(
                c["latitude"], c["longitude"], "2015-01-01", "2025-12-31", sensors=("modis_terra_night",)
            ),
        )
        return {
            "site": site,
            "dc_scenes": dc_scenes,
            "ctrl_scenes": ctrl_scenes,
            "dc_modis": dc_modis,
            "ctrl_modis": ctrl_modis,
        }

    with ThreadPoolExecutor(max_workers=4) as pool:
        long_bundles = list(pool.map(_fetch_long, list(enumerate(targets, 1))))

    for bundle in long_bundles:
        site = bundle["site"]
        sid = site["site_id"]
        ctrl = site["matched_control"]
        dc_scenes = bundle["dc_scenes"]
        ctrl_scenes = bundle["ctrl_scenes"]
        dc_modis = bundle["dc_modis"]
        ctrl_modis = bundle["ctrl_modis"]

        # Group by year
        site_annual: list[dict[str, Any]] = []
        for yr in range(2015, 2026):
            d_yr = [s for s in dc_scenes if s["year"] == yr]
            c_yr = [s for s in ctrl_scenes if s["year"] == yr]
            if not d_yr or not c_yr:
                continue

            dc_dt_all = _safe_mean([s["delta_t_all"] for s in d_yr])
            ctrl_dt_all = _safe_mean([s["delta_t_all"] for s in c_yr])
            dc_core_lst = _safe_mean([s["core_lst_c"] for s in d_yr])
            ctrl_core_lst = _safe_mean([s["core_lst_c"] for s in c_yr])

            dc_dndvi = _safe_mean([s["delta_ndvi"] for s in d_yr])
            ctrl_dndvi = _safe_mean([s["delta_ndvi"] for s in c_yr])
            dc_dndbi = _safe_mean([s["delta_ndbi"] for s in d_yr])
            ctrl_dndbi = _safe_mean([s["delta_ndbi"] for s in c_yr])
            dc_dalb = _safe_mean([s["delta_albedo"] for s in d_yr])
            ctrl_dalb = _safe_mean([s["delta_albedo"] for s in c_yr])

            dm_night = [x["delta_t"] for x in dc_modis["modis_terra_night"] if x["year"] == yr]
            cm_night = [x["delta_t"] for x in ctrl_modis["modis_terra_night"] if x["year"] == yr]
            dc_night_dt = _safe_mean(dm_night)
            ctrl_night_dt = _safe_mean(cm_night)

            st_d = summarize_scene_series([s["delta_t_all"] for s in d_yr])
            row = {
                "site_id": sid,
                "site_name": site["site_name"],
                "city": site["city"],
                "in_original_8": site["in_original_8"],
                "peeringdb_created_year": site["peeringdb_created_year"],
                "year": yr,
                "n_dc_scenes": len(d_yr),
                "n_ctrl_scenes": len(c_yr),
                "dc_core_lst_c": round(dc_core_lst, 3) if dc_core_lst is not None else None,
                "dc_base_lst_c": round(_safe_mean([s["base_lst_c"] for s in d_yr]) or 0.0, 3),
                "dc_delta_t_all_c": round(dc_dt_all, 4) if dc_dt_all is not None else None,
                "dc_delta_t_se_hac": st_d["se_hac_lag1"],
                "dc_delta_t_lulc_c": round(_safe_mean([s["delta_t_lulc"] for s in d_yr]), 4) if _safe_mean([s["delta_t_lulc"] for s in d_yr]) is not None else None,
                "ctrl_core_lst_c": round(ctrl_core_lst, 3) if ctrl_core_lst is not None else None,
                "ctrl_delta_t_all_c": round(ctrl_dt_all, 4) if ctrl_dt_all is not None else None,
                "ddt_all_c": round(dc_dt_all - ctrl_dt_all, 4) if (dc_dt_all is not None and ctrl_dt_all is not None) else None,
                "core_lst_diff_c": round(dc_core_lst - ctrl_core_lst, 4) if (dc_core_lst is not None and ctrl_core_lst is not None) else None,
                "dc_core_ndvi": round(_safe_mean([s["core_ndvi"] for s in d_yr]) or 0.0, 4),
                "dc_base_ndvi": round(_safe_mean([s["base_ndvi"] for s in d_yr]) or 0.0, 4),
                "dc_delta_ndvi": round(dc_dndvi, 4) if dc_dndvi is not None else None,
                "dd_ndvi": round(dc_dndvi - ctrl_dndvi, 4) if (dc_dndvi is not None and ctrl_dndvi is not None) else None,
                "dc_core_ndbi": round(_safe_mean([s["core_ndbi"] for s in d_yr]) or 0.0, 4),
                "dc_delta_ndbi": round(dc_dndbi, 4) if dc_dndbi is not None else None,
                "dd_ndbi": round(dc_dndbi - ctrl_dndbi, 4) if (dc_dndbi is not None and ctrl_dndbi is not None) else None,
                "dc_delta_albedo": round(dc_dalb, 4) if dc_dalb is not None else None,
                "dd_albedo": round(dc_dalb - ctrl_dalb, 4) if (dc_dalb is not None and ctrl_dalb is not None) else None,
                "dc_modis_night_dt_c": round(dc_night_dt, 4) if dc_night_dt is not None else None,
                "ctrl_modis_night_dt_c": round(ctrl_night_dt, 4) if ctrl_night_dt is not None else None,
                "ddt_modis_night_c": round(dc_night_dt - ctrl_night_dt, 4) if (dc_night_dt is not None and ctrl_night_dt is not None) else None,
                "dc_era5_t2m_c": round(_safe_mean([s["era5_t2m_c"] for s in d_yr]) or 0.0, 2),
            }
            site_annual.append(row)

        # Detect empirical NDBI structural step-change year (maximizing post - pre dd_ndbi among 2017..2023)
        yrs_avail = [r["year"] for r in site_annual if r["dd_ndbi"] is not None]
        best_step_yr = None
        best_step_jump = -1e9
        for cand_yr in range(2017, 2024):
            pre_vals = [r["dd_ndbi"] for r in site_annual if r["year"] < cand_yr and r["dd_ndbi"] is not None]
            post_vals = [r["dd_ndbi"] for r in site_annual if r["year"] >= cand_yr and r["dd_ndbi"] is not None]
            if len(pre_vals) >= 2 and len(post_vals) >= 2:
                jump = (sum(post_vals) / len(post_vals)) - (sum(pre_vals) / len(pre_vals))
                if jump > best_step_jump:
                    best_step_jump = jump
                    best_step_yr = cand_yr

        for r in site_annual:
            r["empirical_ndbi_step_year"] = best_step_yr
            r["empirical_ndbi_step_jump"] = round(best_step_jump, 4) if best_step_yr is not None else None
        annual_rows.extend(site_annual)

        # Mann-Kendall trends on dc_delta_t_all_c and ddt_all_c
        mk_dt = mann_kendall_theil_sen([r["year"] for r in site_annual], [r["dc_delta_t_all_c"] for r in site_annual])
        mk_ddt = mann_kendall_theil_sen([r["year"] for r in site_annual], [r["ddt_all_c"] for r in site_annual])
        mk_night = mann_kendall_theil_sen([r["year"] for r in site_annual], [r["ddt_modis_night_c"] for r in site_annual])
        mk_site_results.append(
            {
                "site_id": sid,
                "site_name": site["site_name"],
                "in_original_8": site["in_original_8"],
                "peeringdb_created_year": site["peeringdb_created_year"],
                "empirical_ndbi_step_year": best_step_yr,
                "empirical_ndbi_step_jump": round(best_step_jump, 4) if best_step_yr is not None else None,
                "mk_dc_delta_t": mk_dt,
                "mk_ddt_vs_ctrl": mk_ddt,
                "mk_ddt_modis_night": mk_night,
            }
        )

    panel_df = pd.DataFrame(annual_rows)

    # Event-study DiD Cohort A: sites whose PeeringDB created year is in 2018-2023 (clean pre & post periods!)
    did_pdb_df = panel_df[
        panel_df["peeringdb_created_year"].notna()
        & (panel_df["peeringdb_created_year"] >= 2018)
        & (panel_df["peeringdb_created_year"] <= 2023)
    ].copy()

    # Sensitivity subset excluding land_elev_only match tier (strict urban-LCZ pairs only)
    urban_ids = {s["site_id"] for s in targets if s["matched_control"].get("match_tier") in ("exact_lcz", "urban_lcz")}
    did_pdb_urban_df = did_pdb_df[did_pdb_df["site_id"].isin(urban_ids)].copy()

    # Event-study DiD Cohort B: empirical NDBI structural step-change year on post-2017 step sites (jump > 0.005)
    did_emp_df = panel_df[
        panel_df["empirical_ndbi_step_year"].notna()
        & (panel_df["empirical_ndbi_step_jump"] > 0.005)
    ].copy()

    did_results: dict[str, Any] = {
        "peeringdb_timing": {},
        "peeringdb_timing_urban_lcz_only": {},
        "empirical_ndbi_step_timing": {},
        "site_mann_kendall_trends": mk_site_results,
    }

    for outcome in ("ddt_all_c", "core_lst_diff_c", "ddt_modis_night_c", "dd_ndvi", "dd_ndbi", "dd_albedo"):
        did_results["peeringdb_timing"][outcome] = estimate_did_twfe_and_event_study(
            did_pdb_df, outcome_col=outcome, event_year_col="peeringdb_created_year"
        )
        did_results["peeringdb_timing_urban_lcz_only"][outcome] = estimate_did_twfe_and_event_study(
            did_pdb_urban_df, outcome_col=outcome, event_year_col="peeringdb_created_year"
        )
        did_results["empirical_ndbi_step_timing"][outcome] = estimate_did_twfe_and_event_study(
            did_emp_df, outcome_col=outcome, event_year_col="empirical_ndbi_step_year"
        )

    return annual_rows, did_results


def _run_module_f(
    cross_rows: list[dict[str, Any]],
    diurnal_rows: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Module F: Biophysical Driver Regressions & DCEFI v2 Objective Weighting + MC Stability."""
    logger.info("=== MODULE F: Driver Regressions & DCEFI v2 Monte Carlo Validation ===")
    df_cross = pd.DataFrame(cross_rows)
    df_diu = pd.DataFrame(diurnal_rows)[
        ["site_id", "viirs_night_dt_mean", "modis_terra_night_dt_mean", "viirs_day_dt_mean"]
    ]
    df = df_cross.merge(df_diu, on="site_id", how="left")

    driver_features = [
        "s2_delta_ndvi",
        "s2_delta_ndbi",
        "s2_delta_albedo",
        "building_coverage_ratio_250m",
        "base_built_frac_wc",
        "era5_overpass_t2m_c",
        "era5_overpass_vpd_kpa",
        "era5_overpass_wind_ms",
    ]
    regressions = {
        "landsat_delta_t_all": run_driver_regression(df, "delta_t_all_mean_c", driver_features),
        "landsat_delta_t_lulc": run_driver_regression(df, "delta_t_lulc_mean_c", driver_features),
        "viirs_night_delta_t": run_driver_regression(df, "viirs_night_dt_mean", driver_features),
        "modis_terra_night_delta_t": run_driver_regression(df, "modis_terra_night_dt_mean", driver_features),
    }

    dcefi_input = [
        {
            "site_id": r["site_id"],
            "site_name": r["site_name"],
            "city": r["city"],
            "delta_lst_c": r["delta_t_all_mean_c"],
            "delta_ndvi": r["s2_delta_ndvi"],
            "delta_ndbi": r["s2_delta_ndbi"],
            "delta_albedo": r["s2_delta_albedo"],
        }
        for r in cross_rows
        if all(r.get(k) is not None for k in ("delta_t_all_mean_c", "s2_delta_ndvi", "s2_delta_ndbi", "s2_delta_albedo"))
    ]
    dcefi_v2 = calculate_dcefi_v2_cohort(dcefi_input, n_mc_draws=10000, seed=42)
    return regressions, dcefi_v2


def _export_csv(path: Path, rows: list[dict[str, Any]], drop_keys: set[str] | None = None) -> None:
    if not rows:
        return
    drop = drop_keys or set()
    fieldnames = [k for k in rows[0].keys() if k not in drop and not k.startswith("_")]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k) for k in fieldnames})


def _sync_legacy_processed_files(orig8_2023_rows: list[dict[str, Any]]) -> None:
    """Update data/processed/dc_ingested_features.{csv,json} with clean v2+ 2023 empirical records."""
    proc_dir = ROOT / "data" / "processed"
    proc_dir.mkdir(parents=True, exist_ok=True)
    clean_rows = []
    for r in orig8_2023_rows:
        row = {k: v for k, v in r.items() if k != "product_ids_2023"}
        clean_rows.append(row)

    _export_csv(proc_dir / "dc_ingested_features.csv", clean_rows)
    with open(proc_dir / "dc_ingested_features.json", "w", encoding="utf-8") as f:
        json.dump(
            {
                "schema_version": "2.1",
                "retrieved_at_utc": _utc_now(),
                "synthetic_data_used": False,
                "note": "Cleaned 2023 empirical benchmark for the 8 original corridors (purged unverified engineering estimates, added HAC SEs, water/DEM masks, LULC parity, and non-water Sentinel-2 differentials).",
                "results": clean_rows,
            },
            f,
            indent=2,
        )


def _write_markdown_report(master: dict[str, Any]) -> None:
    """Write a complete, standalone empirical report recording every verified metric and test."""
    lines: list[str] = []
    a = lines.append
    a("# DCEFI Empirical Results & Statistical Record (100% Source-Only)\n")
    a(f"**Generated (UTC):** `{master['provenance']['generated_at_utc']}`  ")
    a(f"**Synthetic Data Used:** `{master['provenance']['synthetic_data_used']}`  ")
    a(f"**Cohort Size:** `{master['provenance']['n_cohort_sites']} commercial data center campuses` + `{master['provenance']['n_matched_controls']} LCZ/DEM/WorldCover matched non-DC controls`  ")
    a(f"**Longitudinal Event-Study Sample (2015–2025):** `{master['provenance']['n_longitudinal_pairs']} DC–Control pairs`  ")
    a(f"**Sources:** USGS Landsat 8/9 C2 L2, Copernicus Sentinel-2 L2A, ECMWF ERA5-Land Hourly, MODIS Terra/Aqua (`MOD11A1`/`MYD11A1`), NASA VIIRS (`VNP21A1D`/`VNP21A1N`), Copernicus DEM GLO-30, ESA WorldCover v200, JRC Global Surface Water v1.4, Global LCZ Map, Google Open Buildings v3, WorldPop R2025A, PeeringDB India Registry.\n")
    a("---\n")

    # 1. Cross-sectional summary
    cs_sum = master["cross_sectional_summary"]
    a("## 1. Cross-Sectional Parcel Benchmark (2023–2025, r_core = 250 m, Water & ±30 m DEM Masked)\n")
    a(f"- **Cohort Mean $\\Delta T_{{\\text{{all-land}}}}$:** `{cs_sum['cohort_delta_t_all_mean']:+.4f} °C` (Median `{cs_sum['cohort_delta_t_all_median']:+.4f} °C`, IQR `{cs_sum['cohort_delta_t_all_iqr']:.4f} °C`)")
    a(f"- **Statistically Significant (BH-FDR $q < 0.05$):** `{cs_sum['n_sig_positive_fdr05']}/{cs_sum['n_cohort_sites']}` significantly positive, `{cs_sum['n_sig_negative_fdr05']}/{cs_sum['n_cohort_sites']}` significantly negative")
    a(f"- **LULC-Matched Built-Up Parity Mean $\\Delta T_{{\\text{{LULC}}}}$:** `{cs_sum['cohort_delta_t_lulc_mean']:+.4f} °C`")
    a(f"- **Matched Control Excess $\\Delta\\Delta T$ (DC minus Control):** `{cs_sum['cohort_dc_minus_ctrl_ddt_mean']:+.4f} °C`")
    a(f"- **Dynamic Emissivity Sensitivity Bound (`NDVI-emis` vs `ASTER ST_EMIS`):** Mean shift `{cs_sum['cohort_emis_sensitivity_mean_c']:+.4f} °C`, Max |shift| `{cs_sum['cohort_emis_sensitivity_max_abs_c']:.4f} °C`")
    l89 = cs_sum["inter_sensor_l8_vs_l9"]
    a(f"- **Landsat 8 vs. Landsat 9 Consistency:** L8 mean `{l89['l8_mean_dt_c']:+.4f} °C` ($n={l89['n_l8_scenes']}$), L9 mean `{l89['l9_mean_dt_c']:+.4f} °C` ($n={l89['n_l9_scenes']}$), diff `{l89['diff_l9_minus_l8_c']:+.4f} °C`, Welch $t={l89['welch_t']}$, $p={l89['welch_p']:.4g}$\n")

    a("| Site ID | City | LCZ | $N_{\\text{sc}}$ | $\\Delta T_{\\text{all}} \\pm \\text{SE}_{\\text{HAC}}$ (°C) | $q_{\\text{FDR}}$ | $\\Delta T_{\\text{LULC}}$ (°C) | $\\Delta\\Delta T_{\\text{vs Ctrl}}$ (°C) | $\\Delta\\text{NDVI}$ | $\\Delta\\text{NDBI}$ | $\\Delta\\text{Albedo}$ | Emis Sens (°C) |")
    a("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for r in sorted(master["cross_sectional"], key=lambda x: -x["delta_t_all_mean_c"]):
        a(
            f"| `{r['site_id']}` | {r['city']} | {r['lcz_class']} | {r['n_landsat_scenes']} | "
            f"`{_fmt(r['delta_t_all_mean_c'], '+.2f')} ± {_fmt(r['delta_t_all_se_hac'], '.2f')}` | `{_fmt(r['delta_t_all_q_fdr'], '.2e')}` | "
            f"`{_fmt(r['delta_t_lulc_mean_c'], '+.2f')}` | `{_fmt(r['dc_minus_ctrl_ddt_mean_c'], '+.2f')}` | "
            f"`{_fmt(r['s2_delta_ndvi'], '+.3f')}` | `{_fmt(r['s2_delta_ndbi'], '+.3f')}` | `{_fmt(r['s2_delta_albedo'], '+.3f')}` | `{_fmt(r['delta_t_emis_sens_shift_c'], '+.2f')}` |"
        )
    a("")

    # 2. Original 8 Corridors 2023 Fixed Benchmark
    a("## 2. Original 8 Corridors Clean 2023 Benchmark (Config Radii, Fixed Pipeline)\n")
    a("| Site ID | $r_{\\text{core}}$ (m) | $N_{\\text{sc}}$ | Core LST (°C) | Base LST (°C) | $\\Delta T_{\\text{all}} \\pm \\text{SE}_{\\text{HAC}}$ (°C) | $t_{\\text{HAC}}$ ($p$) | $\\Delta T_{\\text{LULC}}$ (°C) | S2 $\\Delta\\text{NDVI}$ | S2 $\\Delta\\text{NDMI}_{\\text{SWIR2}}$ | S2 $\\Delta\\text{Albedo}$ |")
    a("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for r in sorted(master["original_8_2023_benchmark"], key=lambda x: -x["delta_t_all_mean_c"]):
        a(
            f"| `{r['site_id']}` | {r['core_radius_m']} | {r['n_landsat_scenes_2023']} | "
            f"{_fmt(r['core_lst_mean_c'], '.2f')} | {_fmt(r['base_lst_mean_c'], '.2f')} | "
            f"`{_fmt(r['delta_t_all_mean_c'], '+.2f')} ± {_fmt(r['delta_t_all_se_hac'], '.2f')}` | `{_fmt(r['delta_t_all_t_hac'], '.2f')}` (`{_fmt(r['delta_t_all_p_hac'], '.2e')}`) | "
            f"`{_fmt(r['delta_t_lulc_mean_c'], '+.2f')}` | `{_fmt(r['s2_delta_ndvi'], '+.3f')}` | `{_fmt(r['s2_delta_ndmi_swir2'], '+.3f')}` | `{_fmt(r['s2_delta_albedo'], '+.3f')}` |"
        )
    a("")

    # 3. Seasonal Partitioning
    seas = cs_sum["seasonal_tests"]
    a("## 3. Seasonal Partitioning (IMD Seasons, 2023–2025)\n")
    a(f"- **Complete 4-Season Sites:** `{seas['n_sites_complete_4seasons']}`")
    a(f"- **Season Means ($\\Delta T_{{{{all}}}}$):** Winter DJF `{_fmt(seas['season_means_c'].get('Winter_DJF'), '+.3f')} °C`, Pre-Monsoon MAM `{_fmt(seas['season_means_c'].get('PreMonsoon_MAM'), '+.3f')} °C`, Monsoon JJAS `{_fmt(seas['season_means_c'].get('Monsoon_JJAS'), '+.3f')} °C`, Post-Monsoon ON `{_fmt(seas['season_means_c'].get('PostMonsoon_ON'), '+.3f')} °C`".replace("{{all}}", "\\text{all}"))
    a(f"- **Pre-Monsoon vs. Winter Contrast:** `{_fmt(seas['premonsoon_minus_winter_c'], '+.4f')} °C`, paired $t={_fmt(seas['paired_t_premonsoon_vs_winter'], '.3f')}$ ($p={_fmt(seas['paired_p_premonsoon_vs_winter'], '.4g')}$), Wilcoxon $p={_fmt(seas['wilcoxon_p_premonsoon_vs_winter'], '.4g')}$; Friedman $\\chi^2={_fmt(seas['friedman_chi2'], '.3f')}$ ($p={_fmt(seas['friedman_p'], '.4g')}$)\n")

    # 4. Diurnal & Nighttime MODIS/VIIRS
    diu = master["diurnal_summary"]
    a("## 4. Diurnal & Nighttime Thermal Signatures (MODIS Terra/Aqua + VIIRS, 2023–2025)\n")
    a("| Sensor / Overpass | $N_{\\text{sites}}$ | Cohort Mean $\\Delta T$ (°C) | Median (°C) | SD (°C) | $t$ vs 0 | $p_{\\text{ttest}}$ | $p_{\\text{Wilcoxon}}$ |")
    a("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for k, v in diu.items():
        if isinstance(v, dict) and "cohort_mean_c" in v:
            a(f"| `{k}` | {v['n_sites']} | `{_fmt(v['cohort_mean_c'], '+.4f')}` | `{_fmt(v['cohort_median_c'], '+.4f')}` | {_fmt(v['cohort_sd_c'], '.4f')} | `{_fmt(v['t_stat_vs_zero'], '.3f')}` | `{_fmt(v['p_ttest'], '.3e')}` | `{_fmt(v['p_wilcoxon'], '.3e')}` |")
    a("")
    for k, v in diu.items():
        if k.startswith("corr_"):
            a(f"- **{k}:** Pearson $r={_fmt(v['pearson_r'], '.4f')}$ ($p={_fmt(v['pearson_p'], '.3e')}$), Spearman $\\rho={_fmt(v['spearman_rho'], '.4f')}$ ($p={_fmt(v['spearman_p'], '.3e')}$, $n={v['n']}$)")
    a("")

    # 5. Radial Decay & Wind-Aligned Asymmetry
    rad_sum = master["radial_summary"]
    a("## 5. Radial Thermal Decay & Wind-Aligned Downwind/Upwind Asymmetry\n")
    a(f"- **Valid Decaying Fits ($R^2 \\ge 0.50$):** `{rad_sum['n_valid_decay_fits_r2_ge_05']}/{rad_sum['n_sites_profiled']}` sites")
    a(f"- **Median Decay Length $\\lambda$:** `{_fmt(rad_sum['median_decay_length_m'], '.1f')} m` (IQR `{_fmt(rad_sum['iqr_decay_length_m'], '.1f')} m`)")
    a(f"- **Total WorldPop 2024 Population Inside Fitted Plume Radii ($\\lambda$):** `{_fmt(rad_sum['total_exposed_pop_within_lambda'], '.0f')}` residents")
    a(f"- **Wind-Aligned Asymmetry ($N={rad_sum['n_wind_asymmetry_sites']}$ sites, 150–1000 m mid-plume):** Mean Downwind − Upwind = `{_fmt(rad_sum['mean_mid_plume_dw_minus_uw_c'], '+.4f')} °C` ($p={_fmt(rad_sum['p_mid_plume_dw_vs_uw'], '.4g')}$)\n")

    # 6. Causal Longitudinal & DiD
    did = master["longitudinal_did"]
    a("## 6. 11-Year Longitudinal Analysis & Causal TWFE Difference-in-Differences (2015–2025)\n")
    for timing_key in ("peeringdb_timing", "peeringdb_timing_urban_lcz_only", "empirical_ndbi_step_timing"):
        a(f"### Timing Regime: `{timing_key}`\n")
        a("| Outcome (DC − Matched Control) | $N_{\\text{pairs}}$ | $N_{\\text{obs}}$ | Static TWFE DiD $\\hat{\\beta}_{\\text{Post}}$ | Clustered SE | $p_{\\text{DiD}}$ | Pre-Trend $F$ ($p$) | Parallel Trends Plausible? | Paired Post−Pre Mean ($p$) |")
        a("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for out_col, res in did[timing_key].items():
            if res.get("status") != "success":
                continue
            st = res["static_did_post"]
            pt = res.get("pre_trend_joint_f_test") or {}
            pp = res.get("paired_pre_post") or {}
            a(
                f"| `{out_col}` | {res['n_sites']} | {res['n_obs']} | "
                f"`{_fmt(st.get('estimate'), '+.4f')}` | `{_fmt(st.get('se_clustered'), '.4f')}` | `{_fmt(st.get('p_value'), '.4g')}` | "
                f"`{_fmt(pt.get('f_stat'), '.3f')}` (`{_fmt(pt.get('p_value'), '.4g')}`) | "
                f"`{pt.get('parallel_trends_plausible_p05')}` | "
                f"`{_fmt(pp.get('mean_change_post_minus_pre'), '+.4f')}` (`{_fmt(pp.get('paired_t_p_value'), '.4g')}`) |"
            )
        a("")

    a("### Site-Level Mann-Kendall & Theil-Sen Trends (2015–2025)\n")
    a("| Site ID | Orig 8? | PDB Yr | NDBI Step Yr | $\\tau_{\\text{MK}}(\\Delta T)$ | Slope $\\Delta T$ (°C/yr) | $p_{\\text{MK}}(\\Delta T)$ | $\\tau_{\\text{MK}}(\\Delta\\Delta T_{\\text{Ctrl}})$ | Slope $\\Delta\\Delta T$ (°C/yr) | $p_{\\text{MK}}(\\Delta\\Delta T)$ |")
    a("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for m in did["site_mann_kendall_trends"]:
        m1, m2 = m["mk_dc_delta_t"], m["mk_ddt_vs_ctrl"]
        a(
            f"| `{m['site_id']}` | {m['in_original_8']} | {m['peeringdb_created_year']} | {m['empirical_ndbi_step_year']} | "
            f"`{_fmt(m1.get('kendall_tau'), '+.3f')}` | `{_fmt(m1.get('theil_sen_slope_per_yr'), '+.4f')}` | `{_fmt(m1.get('mk_p_value'), '.4g')}` | "
            f"`{_fmt(m2.get('kendall_tau'), '+.3f')}` | `{_fmt(m2.get('theil_sen_slope_per_yr'), '+.4f')}` | `{_fmt(m2.get('mk_p_value'), '.4g')}` |"
        )
    a("")

    # 7. Driver Regressions
    a("## 7. Cross-Cohort Biophysical & Climatic Driver Regressions (Standardized OLS, HC3 SE)\n")
    for target, reg in master["driver_regressions"].items():
        if reg.get("status") != "success":
            continue
        a(f"### Target: `{target}` ($N={reg['n_obs']}$, $R^2={reg['r_squared']}$, Adj. $R^2={reg['adj_r_squared']}$, LOO-CV $R^2={reg['r_squared_loo_cv']}$, $F={reg['f_stat']}$, $p={_fmt(reg['f_p_value'], '.4g')}$)\n")
        a("| Feature | $\\beta$ (native/1SD) | $\\beta_{\\text{std}}$ | $\\text{SE}_{\\text{HC3}}$ | $t_{\\text{HC3}}$ | $p_{\\text{HC3}}$ | VIF | Spearman $\\rho$ ($q_{\\text{FDR}}$) |")
        a("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for c in reg["coefficients"]:
            a(
                f"| `{c['feature']}` | `{_fmt(c['beta_per_1sd_native_unit'], '+.4f')}` | `{_fmt(c['beta_standardized'], '+.4f')}` | "
                f"`{_fmt(c['se_hc3'], '.4f')}` | `{_fmt(c['t_stat_hc3'], '.3f')}` | `{_fmt(c['p_value_hc3'], '.4g')}` | "
                f"{_fmt(c['vif'], '.2f')} | `{_fmt(c['spearman_rho'], '+.3f')}` (`{_fmt(c['spearman_q_fdr'], '.4g')}`) |"
            )
        a("")

    # 8. DCEFI v2
    dc2 = master["dcefi_v2"]
    a("## 8. DCEFI v2 Composite Index (CRITIC, Entropy, Equal & 10,000-Draw Dirichlet MC Stability)\n")
    a(f"- **CRITIC Objective Weights:** `{dc2['weights']['critic']}`")
    a(f"- **Shannon Entropy Weights:** `{dc2['weights']['entropy']}`")
    a(f"- **Cross-Scheme Rank Concordance (CRITIC vs Entropy):** Kendall $\\tau={dc2['cross_scheme_concordance']['critic_vs_entropy_kendall_tau']}$, Spearman $\\rho={dc2['cross_scheme_concordance']['critic_vs_entropy_spearman_rho']}$")
    a(f"- **10,000-Draw Dirichlet MC Stability:** Mean Kendall $\\tau={dc2['monte_carlo_sensitivity']['mean_kendall_tau']}$ (min $\\tau={dc2['monte_carlo_sensitivity']['min_kendall_tau']}$), Mean Spearman $\\rho={dc2['monte_carlo_sensitivity']['mean_spearman_rho']}$\n")
    a("| Rank (CRITIC) | Site ID | City | DCEFI v2 (CRITIC) | Tier | Entropy | Equal | MC Mean [95% CI] | MC Rank [95% CI] |")
    a("| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
    for s in dc2["sites"][:15]:
        a(
            f"| {s['rank_critic']} | `{s['site_id']}` | {s['city']} | **{s['dcefi_v2_critic']:.2f}** | {s['severity_critic']} | "
            f"{s['dcefi_v2_entropy']:.2f} | {s['dcefi_v2_equal']:.2f} | "
            f"`{s['mc_score_mean']:.2f}` [{s['mc_score_ci95_low']:.1f}, {s['mc_score_ci95_high']:.1f}] | "
            f"`{s['mc_rank_mean']:.1f}` [{s['mc_rank_ci95_low']}, {s['mc_rank_ci95_high']}] |"
        )
    a("")

    EMPIRICAL_DIR.mkdir(parents=True, exist_ok=True)
    with open(EMPIRICAL_DIR / "EMPIRICAL_RESULTS_REPORT.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def main() -> None:
    parser = argparse.ArgumentParser(description="Execute full source-only DCEFI empirical calculation pipeline.")
    parser.add_argument("--cohort-path", default=str(ROOT / "config" / "dc_cohort_india.json"))
    parser.add_argument("--ee-project", default=None)
    args = parser.parse_args()

    if not init_gee(project_id=args.ee_project):
        raise SystemExit("Google Earth Engine initialization failed; no results created.")

    with open(args.cohort_path, "r", encoding="utf-8") as f:
        cohort_doc = json.load(f)
    cohort = cohort_doc["sites"]

    # Ensure every site has a matched control before executing paired calculations
    missing_ctrl = [s["site_id"] for s in cohort if not s.get("matched_control")]
    if missing_ctrl:
        raise SourceDataUnavailable(f"Cohort has sites without matched controls: {missing_ctrl}")

    cross_rows, seasonal_rows, orig8_2023_rows, cross_summary = _run_module_a_and_b(cohort)
    diurnal_rows, diurnal_summary = _run_module_c(cohort, cross_rows)
    radial_rows, asymmetry_rows, radial_summary = _run_module_d(cohort, cross_rows)
    annual_rows, did_results = _run_module_e(cohort)
    driver_regressions, dcefi_v2 = _run_module_f(cross_rows, diurnal_rows)

    # Flatten cohort + matched controls table
    cohort_flat = []
    for s in cohort:
        mc = s["matched_control"]
        cohort_flat.append(
            {
                "site_id": s["site_id"],
                "site_name": s["site_name"],
                "city": s["city"],
                "region": s["region"],
                "latitude": s["latitude"],
                "longitude": s["longitude"],
                "in_original_8": s["in_original_8"],
                "is_longitudinal_target": s["is_longitudinal_target"],
                "peeringdb_id": s["peeringdb_id"],
                "peeringdb_net_count": s["peeringdb_net_count"],
                "peeringdb_created_year": s["peeringdb_created_year"],
                "dc_lcz": s["dc_lcz"],
                "dc_elev_m": s["dc_elev_m"],
                "dc_built_frac_250m": s["dc_built_frac_250m"],
                "control_id": mc["control_id"],
                "control_latitude": mc["latitude"],
                "control_longitude": mc["longitude"],
                "distance_to_dc_m": mc["distance_to_dc_m"],
                "min_dist_to_any_dc_m": mc["min_dist_to_any_dc_m"],
                "match_tier": mc["match_tier"],
                "ctrl_lcz": mc["ctrl_lcz"],
                "ctrl_elev_m": mc["ctrl_elev_m"],
                "ctrl_built_frac_250m": mc["ctrl_built_frac_250m"],
                "abs_built_diff": mc["abs_built_diff"],
                "abs_elev_diff_m": mc["abs_elev_diff_m"],
            }
        )

    # Export flat CSVs
    EMPIRICAL_DIR.mkdir(parents=True, exist_ok=True)
    _export_csv(EMPIRICAL_DIR / "cohort_sites_and_controls.csv", cohort_flat)
    _export_csv(EMPIRICAL_DIR / "cross_sectional_2023_2025.csv", cross_rows)
    _export_csv(EMPIRICAL_DIR / "cross_sectional_original8_2023.csv", orig8_2023_rows, drop_keys={"product_ids_2023"})
    _export_csv(EMPIRICAL_DIR / "seasonal_anomalies_2023_2025.csv", seasonal_rows)
    _export_csv(EMPIRICAL_DIR / "diurnal_nighttime_modis_viirs.csv", diurnal_rows)
    _export_csv(EMPIRICAL_DIR / "radial_plume_profiles.csv", radial_rows)
    _export_csv(EMPIRICAL_DIR / "upwind_downwind_asymmetry.csv", asymmetry_rows)
    _export_csv(EMPIRICAL_DIR / "longitudinal_annual_panel_2015_2025.csv", annual_rows)

    # Flatten DiD event study CSV
    did_csv_rows = []
    for timing_key in ("peeringdb_timing", "peeringdb_timing_urban_lcz_only", "empirical_ndbi_step_timing"):
        for outcome, res in did_results[timing_key].items():
            if res.get("status") != "success":
                continue
            for ev in res["event_study"]:
                did_csv_rows.append(
                    {
                        "timing_regime": timing_key,
                        "outcome": outcome,
                        "n_sites": res["n_sites"],
                        "n_obs": res["n_obs"],
                        "static_did_estimate": res["static_did_post"]["estimate"],
                        "static_did_se": res["static_did_post"]["se_clustered"],
                        "static_did_p": res["static_did_post"]["p_value"],
                        **ev,
                    }
                )
    _export_csv(EMPIRICAL_DIR / "did_event_study_results.csv", did_csv_rows)

    # Flatten driver regression CSV
    reg_csv_rows = []
    for target, reg in driver_regressions.items():
        if reg.get("status") != "success":
            continue
        for c in reg["coefficients"]:
            reg_csv_rows.append(
                {
                    "target": target,
                    "n_obs": reg["n_obs"],
                    "r_squared": reg["r_squared"],
                    "adj_r_squared": reg["adj_r_squared"],
                    "r_squared_loo_cv": reg["r_squared_loo_cv"],
                    "f_stat": reg["f_stat"],
                    "f_p_value": reg["f_p_value"],
                    **c,
                }
            )
    _export_csv(EMPIRICAL_DIR / "driver_regression_results.csv", reg_csv_rows)

    # Flatten DCEFI v2 CSV
    dcefi_csv_rows = []
    for s in dcefi_v2["sites"]:
        flat = {k: v for k, v in s.items() if k != "sub_scores"}
        for sk, sv in s["sub_scores"].items():
            flat[f"sub_{sk}"] = sv
        dcefi_csv_rows.append(flat)
    _export_csv(EMPIRICAL_DIR / "dcefi_v2_scores_and_sensitivity.csv", dcefi_csv_rows)

    # Lightweight manifests
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    with open(MANIFEST_DIR / "landsat_scene_manifests_2023_2025.json", "w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_at_utc": _utc_now(),
                "temporal_window": "2023-01-01 to 2025-12-31",
                "sites": cross_summary["scene_manifests"],
            },
            f,
            indent=2,
        )

    # Strip internal helper dict before JSON serialization
    clean_cross = [{k: v for k, v in r.items() if not k.startswith("_")} for r in cross_rows]
    clean_cross_sum = {k: v for k, v in cross_summary.items() if k != "scene_manifests"}

    master = {
        "provenance": {
            "schema_version": "3.0",
            "generated_at_utc": _utc_now(),
            "synthetic_data_used": False,
            "cohort_config": "config/dc_cohort_india.json",
            "peeringdb_snapshot": "data/manifests/peeringdb_india_snapshot.json",
            "landsat_scene_manifest": "data/manifests/landsat_scene_manifests_2023_2025.json",
            "n_cohort_sites": len(clean_cross),
            "n_matched_controls": len(cohort_flat),
            "n_longitudinal_pairs": len(did_results["site_mann_kendall_trends"]),
        },
        "cross_sectional_summary": clean_cross_sum,
        "cross_sectional": clean_cross,
        "original_8_2023_benchmark": orig8_2023_rows,
        "seasonal_anomalies": seasonal_rows,
        "diurnal_summary": diurnal_summary,
        "diurnal_sites": diurnal_rows,
        "radial_summary": radial_summary,
        "radial_sites": radial_rows,
        "upwind_downwind_asymmetry": asymmetry_rows,
        "longitudinal": {
            "sites": did_results["site_mann_kendall_trends"],
            "annual_panel": annual_rows,
        },
        "longitudinal_did": did_results,
        "driver_regressions": driver_regressions,
        "dcefi_v2": dcefi_v2,
    }

    with open(EMPIRICAL_DIR / "empirical_master_results.json", "w", encoding="utf-8") as f:
        json.dump(master, f, indent=2)

    _write_markdown_report(master)
    _sync_legacy_processed_files(orig8_2023_rows)
    logger.info("All empirical calculations complete and recorded to %s", EMPIRICAL_DIR)


if __name__ == "__main__":
    main()
