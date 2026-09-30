"""
Analytical metrics and composite indices for the DCEFI framework.

Includes:
- Composite Data Centre Environmental Footprint Index (DCEFI)
- Radial thermal plume decay function fitting: T(r) = T_inf + dT_0 * exp(-r / lambda)
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional


def _clip(value: float, min_val: float, max_val: float) -> float:
    return max(min_val, min(max_val, value))


def calculate_dcefi(
    delta_lst_c: float,
    delta_ndvi: float,
    ndbi_core: float,
    ndwi_core: float,
    weights: Optional[Dict[str, float]] = None,
    delta_lst_max: float = 6.0,
    delta_ndvi_max: float = 0.30,
) -> Dict[str, Any]:
    """Calculate the Data Centre Environmental Footprint Index (DCEFI, 0-100).

    Components:
    1. Thermal Anomaly Score: Normalized delta_T (LST_core - LST_baseline).
    2. Vegetation Depletion Score: Normalized loss of canopy vigor (-delta_ndvi).
    3. Built-up Index Score: Scaled core NDBI (impervious surface intensity).
    4. Moisture Deficit Score: Inverted core NDWI (surface dryness).

    # ponytail: linear weighting with fixed component bounds. Upgrade path:
    # Analytic Hierarchy Process (AHP) or entropy-weighted MCDA across ecoregions.
    """
    default_weights = {
        "thermal": 0.40,
        "vegetation": 0.25,
        "builtup": 0.20,
        "moisture": 0.15,
    }
    w = weights or default_weights
    w_sum = sum(w.values())
    w = {k: v / w_sum for k, v in w.items()}

    # 1. Thermal score (0 to 1): 0 = no thermal anomaly, 1 = dT >= delta_lst_max
    thermal_sub = _clip(delta_lst_c / delta_lst_max, 0.0, 1.0) if delta_lst_max > 0 else 0.0

    # 2. Vegetation score (0 to 1): higher indicates greater vegetative loss (-delta_ndvi)
    # A negative delta_ndvi indicates depletion relative to baseline
    veg_loss = -delta_ndvi
    veg_sub = _clip(veg_loss / delta_ndvi_max, 0.0, 1.0) if delta_ndvi_max > 0 else 0.0

    # 3. Built-up score (0 to 1): NDBI typically ranges from -0.3 to +0.3
    # Shift and scale: maps [-0.2, 0.3] -> [0, 1]
    builtup_sub = _clip((ndbi_core + 0.20) / 0.50, 0.0, 1.0)

    # 4. Moisture deficit score (0 to 1): lower NDWI indicates drier surface
    # Shift and scale: maps [-0.5, 0.0] -> [1, 0]
    moisture_sub = _clip((-ndwi_core) / 0.50, 0.0, 1.0)

    composite_score = round(
        100.0 * (
            w["thermal"] * thermal_sub
            + w["vegetation"] * veg_sub
            + w["builtup"] * builtup_sub
            + w["moisture"] * moisture_sub
        ),
        2,
    )

    if composite_score < 25.0:
        severity = "Low"
    elif composite_score < 50.0:
        severity = "Moderate"
    elif composite_score < 75.0:
        severity = "High"
    else:
        severity = "Critical"

    return {
        "dcefi_score": composite_score,
        "severity": severity,
        "sub_scores": {
            "thermal": round(thermal_sub, 3),
            "vegetation_depletion": round(veg_sub, 3),
            "builtup_density": round(builtup_sub, 3),
            "moisture_deficit": round(moisture_sub, 3),
        },
        "weights_applied": w,
    }


def fit_radial_decay(
    radii_m: List[float],
    temperatures_c: List[float],
    t_ambient_c: Optional[float] = None,
) -> Dict[str, Any]:
    """Fit radial thermal dispersion profile: T(r) = T_inf + delta_T0 * exp(-r / lambda).

    Parameters:
    - radii_m: List of radial distances from facility centroid in meters (must be sorted ascending).
    - temperatures_c: Mean LST observed at corresponding concentric radius.
    - t_ambient_c: Optional asymptotic ambient temperature T_inf. If omitted, uses the outermost reading.

    Returns:
    - delta_t0_c: Peak core thermal anomaly over ambient (°C).
    - decay_length_m: Characteristic thermal plume decay distance lambda (meters).
    - t_ambient_c: Ambient background temperature T_inf (°C).
    - r_squared: Coefficient of determination for logarithmic linear fit.

    # ponytail: log-linear transformation of (T(r) - T_inf) against r.
    # Upgrade path: non-linear Levenberg-Marquardt with atmospheric wind drift parameter.
    """
    if len(radii_m) != len(temperatures_c):
        raise ValueError("radii_m and temperatures_c must have identical lengths.")
    if len(radii_m) < 3:
        raise ValueError("At least 3 radial observation points required for decay fitting.")

    # Sort pairs by radius ascending
    paired = sorted(zip(radii_m, temperatures_c), key=lambda x: x[0])
    r_vals = [p[0] for p in paired]
    t_vals = [p[1] for p in paired]

    # Asymptotic ambient baseline: outermost point minus small epsilon if not provided
    t_inf = t_ambient_c if t_ambient_c is not None else (t_vals[-1] - 0.1)

    # Filter points where T(r) > t_inf for valid logarithm
    valid_points = [(r, t - t_inf) for r, t in zip(r_vals, t_vals) if (t - t_inf) > 0.01]
    if len(valid_points) < 2:
        return {
            "delta_t0_c": 0.0,
            "decay_length_m": 0.0,
            "t_ambient_c": round(t_inf, 2),
            "r_squared": 0.0,
            "status": "non_decaying_profile",
        }

    # Linear regression: ln(dT) = ln(dT0) - (1 / lambda) * r
    # y = a + b * x, where x = r, y = ln(dT), b = -1 / lambda, a = ln(dT0)
    xs = [pt[0] for pt in valid_points]
    ys = [math.log(pt[1]) for pt in valid_points]
    n = len(xs)

    x_mean = sum(xs) / n
    y_mean = sum(ys) / n

    ss_xx = sum((x - x_mean) ** 2 for x in xs)
    ss_xy = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys))
    ss_yy = sum((y - y_mean) ** 2 for y in ys)

    if ss_xx == 0 or ss_xy >= 0:
        # No decay (temperature does not decrease with radius)
        return {
            "delta_t0_c": round(math.exp(y_mean), 2),
            "decay_length_m": float("inf"),
            "t_ambient_c": round(t_inf, 2),
            "r_squared": 0.0,
            "status": "flat_or_inversion",
        }

    b = ss_xy / ss_xx
    a = y_mean - b * x_mean

    lambda_decay = -1.0 / b
    delta_t0 = math.exp(a)
    r_sq = (ss_xy ** 2) / (ss_xx * ss_yy) if (ss_xx * ss_yy) > 0 else 0.0

    return {
        "delta_t0_c": round(delta_t0, 2),
        "decay_length_m": round(lambda_decay, 1),
        "t_ambient_c": round(t_inf, 2),
        "r_squared": round(_clip(r_sq, 0.0, 1.0), 3),
        "status": "success",
    }
