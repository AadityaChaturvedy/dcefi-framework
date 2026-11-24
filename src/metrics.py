"""
Analytical metrics and composite indices for the DCEFI framework.

Includes:
- Legacy DCEFI v1 (`calculate_dcefi`) kept backward-compatible with weight validation.
- Scientifically consistent DCEFI v2 (`calculate_dcefi_v2`, CRITIC, Entropy, Equal, Monte Carlo Dirichlet sensitivity).
- Nonlinear least-squares radial thermal plume decay fitting (`fit_radial_decay`):
  T(r) = T_inf + delta_T0 * exp(-r / lambda).
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
from scipy.optimize import least_squares
from scipy.stats import kendalltau, spearmanr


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
    """Calculate legacy DCEFI v1 (0-100) with explicit weight validation."""
    default_weights = {
        "thermal": 0.40,
        "vegetation": 0.25,
        "builtup": 0.20,
        "moisture": 0.15,
    }
    if weights is None:
        w = dict(default_weights)
    else:
        required = set(default_weights.keys())
        if set(weights.keys()) != required:
            raise ValueError(f"weights must contain exact keys {sorted(required)}")
        if any(float(v) < 0.0 for v in weights.values()):
            raise ValueError("weights must be non-negative")
        w = {k: float(v) for k, v in weights.items()}

    w_sum = sum(w.values())
    if w_sum <= 0.0:
        raise ValueError("weights must sum to a positive value")
    w = {k: v / w_sum for k, v in w.items()}

    thermal_sub = _clip(delta_lst_c / delta_lst_max, 0.0, 1.0) if delta_lst_max > 0 else 0.0
    veg_sub = _clip((-delta_ndvi) / delta_ndvi_max, 0.0, 1.0) if delta_ndvi_max > 0 else 0.0
    builtup_sub = _clip((ndbi_core + 0.20) / 0.50, 0.0, 1.0)
    moisture_sub = _clip((-ndwi_core) / 0.50, 0.0, 1.0)

    composite_score = round(
        100.0
        * (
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


def _classify_severity(score: float) -> str:
    if score < 25.0:
        return "Low"
    if score < 50.0:
        return "Moderate"
    if score < 75.0:
        return "High"
    return "Critical"


def compute_objective_weights(matrix: np.ndarray, keys: Sequence[str]) -> Dict[str, Dict[str, float]]:
    """Compute Equal, Shannon Entropy, and CRITIC objective weights on normalized [0, 1] matrix (N x M)."""
    n, m = matrix.shape
    if n < 2 or m != len(keys):
        raise ValueError("Invalid indicator matrix dimensions for objective weighting.")

    # 1. Equal weights
    w_equal = np.full(m, 1.0 / m)

    # 2. Shannon Entropy weights (Diakoulaki / standard MCDA)
    col_sums = matrix.sum(axis=0)
    p = np.where(col_sums > 0, matrix / np.where(col_sums > 0, col_sums, 1.0), 1.0 / n)
    k_ent = 1.0 / math.log(n)
    entropy = np.zeros(m)
    for j in range(m):
        pj = p[:, j]
        mask = pj > 0
        entropy[j] = -k_ent * float(np.sum(pj[mask] * np.log(pj[mask])))
    div = np.maximum(0.0, 1.0 - entropy)
    w_entropy = div / div.sum() if div.sum() > 0 else w_equal

    # 3. CRITIC weights (Diakoulaki et al., 1995): C_j = sigma_j * sum_k (1 - r_jk)
    stds = np.std(matrix, axis=0, ddof=1)
    if np.any(stds == 0):
        corr = np.eye(m)
    else:
        corr = np.corrcoef(matrix, rowvar=False)
        corr = np.nan_to_num(corr, nan=0.0)
    conflict = np.sum(1.0 - corr, axis=1)
    c_j = stds * conflict
    w_critic = c_j / c_j.sum() if c_j.sum() > 0 else w_equal

    return {
        "equal": {k: float(round(v, 6)) for k, v in zip(keys, w_equal)},
        "entropy": {k: float(round(v, 6)) for k, v in zip(keys, w_entropy)},
        "critic": {k: float(round(v, 6)) for k, v in zip(keys, w_critic)},
    }


def calculate_dcefi_v2_cohort(
    records: List[Dict[str, Any]],
    n_mc_draws: int = 10000,
    seed: int = 42,
) -> Dict[str, Any]:
    """Compute strictly differential DCEFI v2 across a site cohort with objective weights & MC rank stability.

    All four sub-indicators are core-minus-baseline differentials (no McFeeters NDWI bug):
    1. thermal_anomaly:     +delta_lst_c   (higher = warmer core vs baseline)
    2. canopy_depletion:    -delta_ndvi    (higher = greater vegetation deficit)
    3. builtup_contrast:    +delta_ndbi    (higher = denser impervious/SWIR contrast)
    4. albedo_deficit:      -delta_albedo  (higher = darker radiative surface relative to baseline)

    Each indicator is normalized empirically across the cohort using min-max scaling [0, 1].
    """
    if len(records) < 3:
        raise ValueError("At least 3 site records required for cohort DCEFI v2 normalization.")

    keys = ["thermal_anomaly", "canopy_depletion", "builtup_contrast", "albedo_deficit"]
    raw_cols = np.array(
        [
            [
                float(r["delta_lst_c"]),
                -float(r["delta_ndvi"]),
                float(r["delta_ndbi"]),
                -float(r["delta_albedo"]),
            ]
            for r in records
        ],
        dtype=float,
    )

    col_min = np.min(raw_cols, axis=0)
    col_max = np.max(raw_cols, axis=0)
    span = np.where((col_max - col_min) > 1e-9, col_max - col_min, 1.0)
    norm_mat = (raw_cols - col_min) / span

    weights_map = compute_objective_weights(norm_mat, keys)
    w_critic_vec = np.array([weights_map["critic"][k] for k in keys], dtype=float)
    w_entropy_vec = np.array([weights_map["entropy"][k] for k in keys], dtype=float)
    w_equal_vec = np.array([weights_map["equal"][k] for k in keys], dtype=float)

    scores_critic = 100.0 * (norm_mat @ w_critic_vec)
    scores_entropy = 100.0 * (norm_mat @ w_entropy_vec)
    scores_equal = 100.0 * (norm_mat @ w_equal_vec)

    # Ranks (1 = highest impact)
    def _ranks(arr: np.ndarray) -> np.ndarray:
        order = np.argsort(-arr, kind="mergesort")
        ranks = np.empty_like(order)
        ranks[order] = np.arange(1, len(arr) + 1)
        return ranks

    rank_critic = _ranks(scores_critic)
    rank_entropy = _ranks(scores_entropy)
    rank_equal = _ranks(scores_equal)

    # 10,000-draw Dirichlet Monte Carlo weight sensitivity centered on CRITIC weights (conc = 20 * w)
    rng = np.random.default_rng(seed)
    alpha = np.maximum(1.0, 20.0 * w_critic_vec)
    mc_weights = rng.dirichlet(alpha, size=n_mc_draws)  # (D, 4)
    mc_scores = 100.0 * (norm_mat @ mc_weights.T)  # (N, D)

    mc_ranks = np.empty_like(mc_scores, dtype=float)
    for d in range(n_mc_draws):
        mc_ranks[:, d] = _ranks(mc_scores[:, d])

    taus = []
    rhos = []
    for d in range(min(2000, n_mc_draws)):
        tau_val = kendalltau(scores_critic, mc_scores[:, d]).statistic
        rho_val = spearmanr(scores_critic, mc_scores[:, d]).statistic
        taus.append(float(tau_val))
        rhos.append(float(rho_val))

    site_outputs = []
    for idx, rec in enumerate(records):
        site_outputs.append(
            {
                "site_id": rec["site_id"],
                "site_name": rec["site_name"],
                "city": rec.get("city", ""),
                "sub_scores": {k: round(float(norm_mat[idx, j]), 4) for j, k in enumerate(keys)},
                "dcefi_v2_critic": round(float(scores_critic[idx]), 2),
                "severity_critic": _classify_severity(float(scores_critic[idx])),
                "rank_critic": int(rank_critic[idx]),
                "dcefi_v2_entropy": round(float(scores_entropy[idx]), 2),
                "rank_entropy": int(rank_entropy[idx]),
                "dcefi_v2_equal": round(float(scores_equal[idx]), 2),
                "rank_equal": int(rank_equal[idx]),
                "mc_score_mean": round(float(np.mean(mc_scores[idx])), 2),
                "mc_score_ci95_low": round(float(np.percentile(mc_scores[idx], 2.5)), 2),
                "mc_score_ci95_high": round(float(np.percentile(mc_scores[idx], 97.5)), 2),
                "mc_rank_mean": round(float(np.mean(mc_ranks[idx])), 2),
                "mc_rank_ci95_low": int(np.percentile(mc_ranks[idx], 2.5)),
                "mc_rank_ci95_high": int(np.percentile(mc_ranks[idx], 97.5)),
            }
        )

    site_outputs.sort(key=lambda x: -x["dcefi_v2_critic"])
    return {
        "method": "DCEFI v2 strictly differential MCDA with empirical min-max scaling",
        "normalization_bounds": {
            k: {"min": round(float(col_min[j]), 4), "max": round(float(col_max[j]), 4)}
            for j, k in enumerate(keys)
        },
        "weights": weights_map,
        "cross_scheme_concordance": {
            "critic_vs_entropy_kendall_tau": round(float(kendalltau(scores_critic, scores_entropy).statistic), 4),
            "critic_vs_equal_kendall_tau": round(float(kendalltau(scores_critic, scores_equal).statistic), 4),
            "critic_vs_entropy_spearman_rho": round(float(spearmanr(scores_critic, scores_entropy).statistic), 4),
            "critic_vs_equal_spearman_rho": round(float(spearmanr(scores_critic, scores_equal).statistic), 4),
        },
        "monte_carlo_sensitivity": {
            "n_draws": n_mc_draws,
            "dirichlet_alpha": [round(float(a), 3) for a in alpha],
            "mean_kendall_tau": round(float(np.mean(taus)), 4),
            "min_kendall_tau": round(float(np.min(taus)), 4),
            "mean_spearman_rho": round(float(np.mean(rhos)), 4),
        },
        "sites": site_outputs,
    }


def fit_radial_decay(
    radii_m: List[float],
    temperatures_c: List[float],
    t_ambient_c: Optional[float] = None,
) -> Dict[str, Any]:
    """Fit radial thermal dispersion profile: T(r) = T_inf + delta_T0 * exp(-r / lambda).

    Uses bounded nonlinear least squares (`scipy.optimize.least_squares`) in
    temperature space, eliminating the biased log-linear OLS + arbitrary -0.1C offset.
    Computes temperature-space R^2, RMSE, and asymptotic 95% confidence intervals.
    """
    if len(radii_m) != len(temperatures_c):
        raise ValueError("radii_m and temperatures_c must have identical lengths.")
    if len(radii_m) < 3:
        raise ValueError("At least 3 radial observation points required for decay fitting.")

    paired = sorted(zip(radii_m, temperatures_c), key=lambda x: x[0])
    r = np.array([float(p[0]) for p in paired], dtype=float)
    t = np.array([float(p[1]) for p in paired], dtype=float)

    # Check if profile actually decays from core to outer rings
    if float(t[0] - t[-1]) <= 0.05 and (t_ambient_c is None or float(t[0] - t_ambient_c) <= 0.05):
        t_inf_est = float(t_ambient_c) if t_ambient_c is not None else float(t[-1])
        return {
            "delta_t0_c": 0.0,
            "decay_length_m": 0.0,
            "t_ambient_c": round(t_inf_est, 2),
            "r_squared": 0.0,
            "rmse_c": round(float(np.std(t)), 3),
            "delta_t0_ci95": None,
            "decay_length_ci95": None,
            "status": "non_decaying_profile",
        }

    if t_ambient_c is not None:
        t_inf_fixed = float(t_ambient_c)
        dt_init = max(0.2, float(t[0] - t_inf_fixed))
        p0 = np.array([dt_init, 500.0])
        bounds = ([0.0, 40.0], [25.0, 6000.0])

        def resid(params: np.ndarray) -> np.ndarray:
            dt0, lam = params
            return (t_inf_fixed + dt0 * np.exp(-r / lam)) - t

        res = least_squares(resid, p0, bounds=bounds, loss="soft_l1", f_scale=0.5, max_nfev=2000)
        dt0_hat, lam_hat = float(res.x[0]), float(res.x[1])
        t_inf_hat = t_inf_fixed
        pred = t_inf_hat + dt0_hat * np.exp(-r / lam_hat)
        dof = max(1, len(r) - 2)
    else:
        t_min = float(np.min(t))
        t_max = float(np.max(t))
        t_inf_init = float(t[-1])
        dt_init = max(0.2, float(t[0] - t_inf_init))
        p0 = np.array([t_inf_init, dt_init, 500.0])
        bounds = ([t_min - 5.0, 0.0, 40.0], [t_max + 2.0, 25.0, 6000.0])

        def resid_free(params: np.ndarray) -> np.ndarray:
            t_inf_v, dt0, lam = params
            return (t_inf_v + dt0 * np.exp(-r / lam)) - t

        res = least_squares(resid_free, p0, bounds=bounds, loss="soft_l1", f_scale=0.5, max_nfev=2000)
        t_inf_hat, dt0_hat, lam_hat = float(res.x[0]), float(res.x[1]), float(res.x[2])
        pred = t_inf_hat + dt0_hat * np.exp(-r / lam_hat)
        dof = max(1, len(r) - 3)

    residuals = t - pred
    ss_res = float(np.sum(residuals ** 2))
    ss_tot = float(np.sum((t - np.mean(t)) ** 2))
    r_sq = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 0.0
    rmse = math.sqrt(ss_res / len(r))

    # Reject degenerate flat solutions where lambda pinned near upper bound or dt0 ~ 0
    if dt0_hat < 0.05 or r_sq <= 0.0:
        return {
            "delta_t0_c": round(dt0_hat, 2),
            "decay_length_m": float("inf") if lam_hat >= 5900 else round(lam_hat, 1),
            "t_ambient_c": round(t_inf_hat, 2),
            "r_squared": round(_clip(r_sq, 0.0, 1.0), 3),
            "rmse_c": round(rmse, 3),
            "delta_t0_ci95": None,
            "decay_length_ci95": None,
            "status": "flat_or_inversion",
        }

    # Asymptotic covariance matrix from Jacobian J
    dt0_ci = None
    lam_ci = None
    try:
        j = res.jac
        s2 = ss_res / dof
        jtj_inv = np.linalg.pinv(j.T @ j) * s2
        se = np.sqrt(np.maximum(0.0, np.diag(jtj_inv)))
        idx_dt = 0 if t_ambient_c is not None else 1
        idx_lam = 1 if t_ambient_c is not None else 2
        from scipy.stats import t as t_dist

        t_crit = float(t_dist.ppf(0.975, df=dof))
        dt0_ci = [round(max(0.0, dt0_hat - t_crit * se[idx_dt]), 2), round(dt0_hat + t_crit * se[idx_dt], 2)]
        lam_ci = [round(max(0.0, lam_hat - t_crit * se[idx_lam]), 1), round(lam_hat + t_crit * se[idx_lam], 1)]
    except Exception:
        pass

    return {
        "delta_t0_c": round(dt0_hat, 2),
        "decay_length_m": round(lam_hat, 1),
        "t_ambient_c": round(t_inf_hat, 2),
        "r_squared": round(_clip(r_sq, 0.0, 1.0), 3),
        "rmse_c": round(rmse, 3),
        "delta_t0_ci95": dt0_ci,
        "decay_length_ci95": lam_ci,
        "status": "success",
    }
