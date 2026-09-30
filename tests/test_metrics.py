"""Unit tests for DCEFI composite index and radial decay analytics."""

import unittest
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.metrics import calculate_dcefi, fit_radial_decay


class TestMetrics(unittest.TestCase):

    def test_dcefi_typical_values(self):
        # Rabale 2023 empirical indicators
        result = calculate_dcefi(
            delta_lst_c=4.79,
            delta_ndvi=-0.156,
            ndbi_core=0.073,
            ndwi_core=-0.268,
        )
        self.assertIn("dcefi_score", result)
        score = result["dcefi_score"]
        self.assertTrue(0.0 <= score <= 100.0)
        self.assertIn(result["severity"], ["Moderate", "High", "Critical"])
        self.assertIn("thermal", result["sub_scores"])
        self.assertAlmostEqual(sum(result["weights_applied"].values()), 1.0)

    def test_dcefi_bounds(self):
        # Zero anomaly
        zero = calculate_dcefi(
            delta_lst_c=0.0,
            delta_ndvi=0.0,
            ndbi_core=-0.25,
            ndwi_core=0.1,
        )
        self.assertEqual(zero["dcefi_score"], 0.0)
        self.assertEqual(zero["severity"], "Low")

        # Maxed anomaly
        extreme = calculate_dcefi(
            delta_lst_c=10.0,
            delta_ndvi=-0.50,
            ndbi_core=0.50,
            ndwi_core=-0.60,
        )
        self.assertEqual(extreme["dcefi_score"], 100.0)
        self.assertEqual(extreme["severity"], "Critical")

    def test_dcefi_custom_weights(self):
        custom = calculate_dcefi(
            delta_lst_c=3.0,
            delta_ndvi=-0.15,
            ndbi_core=0.0,
            ndwi_core=-0.2,
            weights={"thermal": 1.0, "vegetation": 0.0, "builtup": 0.0, "moisture": 0.0},
        )
        # thermal_sub = 3.0 / 6.0 = 0.50 -> score = 50.0
        self.assertEqual(custom["dcefi_score"], 50.0)

    def test_radial_decay_synthetic_fit(self):
        # Generate synthetic decay profile: T(r) = 35.0 + 5.0 * exp(-r / 500.0)
        radii = [100.0, 250.0, 500.0, 750.0, 1000.0, 1500.0]
        t_ambient = 35.0
        delta_t0_true = 5.0
        lambda_true = 500.0
        temps = [t_ambient + delta_t0_true * math.exp(-r / lambda_true) for r in radii]

        res = fit_radial_decay(radii, temps, t_ambient_c=t_ambient)
        self.assertEqual(res["status"], "success")
        self.assertAlmostEqual(res["delta_t0_c"], delta_t0_true, delta=0.1)
        self.assertAlmostEqual(res["decay_length_m"], lambda_true, delta=5.0)
        self.assertGreater(res["r_squared"], 0.99)

    def test_radial_decay_validation(self):
        # Mismatched lengths
        with self.assertRaises(ValueError):
            fit_radial_decay([100.0, 200.0], [38.0])

        # Too few points
        with self.assertRaises(ValueError):
            fit_radial_decay([100.0, 200.0], [38.0, 36.0])


if __name__ == "__main__":
    unittest.main()
