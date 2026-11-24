"""Integrity, schema, provenance, and zero-synthetic verification tests for empirical results."""

import csv
import json
import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.metrics import calculate_dcefi_v2_cohort, fit_radial_decay


class TestEmpiricalIntegrity(unittest.TestCase):
    def test_no_synthetic_fallback_strings_in_core_modules(self):
        forbidden = ("mock", "synthetic_fallback", "random.uniform", "np.random.normal")
        for rel in ("src/ingestion.py", "scripts/build_cohort.py", "scripts/run_empirical_calculations.py"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for term in forbidden:
                self.assertNotIn(term, text, msg=f"Unexpected term {term!r} found in {rel}")

    def test_empirical_master_results_provenance_and_consistency(self):
        master_path = ROOT / "data" / "empirical" / "empirical_master_results.json"
        if not master_path.exists():
            self.skipTest("empirical_master_results.json not yet generated")

        with open(master_path, "r", encoding="utf-8") as f:
            master = json.load(f)

        prov = master["provenance"]
        self.assertIs(prov["synthetic_data_used"], False)
        self.assertGreaterEqual(prov["n_cohort_sites"], 40)
        self.assertEqual(prov["n_cohort_sites"], prov["n_matched_controls"])
        self.assertGreaterEqual(prov["n_longitudinal_pairs"], 15)

        cross = master["cross_sectional"]
        self.assertEqual(len(cross), prov["n_cohort_sites"])
        for row in cross:
            self.assertGreaterEqual(row["n_landsat_scenes"], 10)
            self.assertGreaterEqual(row["s2_valid_scenes"], 5)
            self.assertTrue(math.isfinite(row["delta_t_all_mean_c"]))
            self.assertTrue(math.isfinite(row["delta_t_all_se_hac"]))
            self.assertGreater(row["delta_t_all_se_hac"], 0.0)
            self.assertIsNotNone(row["s2_delta_ndmi_swir2"])
            self.assertIsNotNone(row["s2_delta_albedo"])

        # Verify EMPIRICAL_RESULTS_REPORT.md has no leaked Python artifacts
        report_txt = (ROOT / "data" / "empirical" / "EMPIRICAL_RESULTS_REPORT.md").read_text(encoding="utf-8")
        self.assertNotIn("<built-in function", report_txt)
        self.assertNotIn("None", report_txt)

        # Verify scene manifest provenance has real USGS Landsat IDs
        manifest_path = ROOT / prov["landsat_scene_manifest"]
        self.assertTrue(manifest_path.exists())
        with open(manifest_path, "r", encoding="utf-8") as f:
            man = json.load(f)
        for row in cross:
            scenes = man["sites"][row["site_id"]]
            self.assertEqual(len(scenes), row["n_landsat_scenes"])
            for sc in scenes:
                self.assertTrue(
                    sc["product_id"].startswith("LC08_") or sc["product_id"].startswith("LC09_"),
                    msg=f"Unexpected Landsat product_id: {sc['product_id']}",
                )

        # Verify CSV parity for cross_sectional_2023_2025.csv
        with open(ROOT / "data" / "empirical" / "cross_sectional_2023_2025.csv", "r", encoding="utf-8") as f:
            csv_rows = list(csv.DictReader(f))
        self.assertEqual(len(csv_rows), len(cross))

        # Verify DCEFI v2 formula parity
        dcefi_sites = {s["site_id"]: s for s in master["dcefi_v2"]["sites"]}
        dcefi_in = [
            {
                "site_id": r["site_id"],
                "site_name": r["site_name"],
                "city": r["city"],
                "delta_lst_c": r["delta_t_all_mean_c"],
                "delta_ndvi": r["s2_delta_ndvi"],
                "delta_ndbi": r["s2_delta_ndbi"],
                "delta_albedo": r["s2_delta_albedo"],
            }
            for r in cross
        ]
        recomputed = calculate_dcefi_v2_cohort(dcefi_in, n_mc_draws=500, seed=42)
        for s in recomputed["sites"]:
            self.assertAlmostEqual(s["dcefi_v2_critic"], dcefi_sites[s["site_id"]]["dcefi_v2_critic"], places=2)

    def test_fit_radial_decay_free_ambient(self):
        radii = [75.0, 225.0, 400.0, 625.0, 875.0, 1250.0, 2000.0, 3250.0]
        temps = [35.0 + 4.5 * math.exp(-r / 650.0) for r in radii]
        res = fit_radial_decay(radii, temps)
        self.assertEqual(res["status"], "success")
        self.assertAlmostEqual(res["t_ambient_c"], 35.0, delta=0.15)
        self.assertAlmostEqual(res["delta_t0_c"], 4.5, delta=0.2)
        self.assertAlmostEqual(res["decay_length_m"], 650.0, delta=40.0)
        self.assertGreater(res["r_squared"], 0.99)


if __name__ == "__main__":
    unittest.main()
