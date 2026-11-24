"""Statistical inference, causal Difference-in-Differences, and regression engine for DCEFI."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Sequence

import numpy as np
import pandas as pd
from scipy import stats


def summarize_scene_series(
    values: Sequence[float],
    n_boot: int = 2000,
    seed: int = 42,
) -> Dict[str, Any]:
    """Summarize a time-ordered per-scene anomaly series with lag-1 HAC SE and nonparametric checks."""
    arr = np.asarray([float(v) for v in values if v is not None and math.isfinite(float(v))], dtype=float)
    n = len(arr)
    if n == 0:
        return {
            "n_scenes": 0,
            "mean": None,
            "median": None,
            "sd": None,
            "iqr": None,
            "se_naive": None,
            "lag1_autocorr": None,
            "se_hac_lag1": None,
            "ci95_hac_low": None,
            "ci95_hac_high": None,
            "ci95_boot_low": None,
            "ci95_boot_high": None,
            "t_stat_hac": None,
            "p_value_ttest_hac": None,
            "wilcoxon_stat": None,
            "p_value_wilcoxon": None,
        }

    mean_v = float(np.mean(arr))
    median_v = float(np.median(arr))
    q75, q25 = np.percentile(arr, [75, 25])
    iqr_v = float(q75 - q25)
    if n == 1:
        return {
            "n_scenes": 1,
            "mean": round(mean_v, 4),
            "median": round(median_v, 4),
            "sd": None,
            "iqr": 0.0,
            "se_naive": None,
            "lag1_autocorr": None,
            "se_hac_lag1": None,
            "ci95_hac_low": None,
            "ci95_hac_high": None,
            "ci95_boot_low": None,
            "ci95_boot_high": None,
            "t_stat_hac": None,
            "p_value_ttest_hac": None,
            "wilcoxon_stat": None,
            "p_value_wilcoxon": None,
        }

    sd_v = float(np.std(arr, ddof=1))
    se_naive = sd_v / math.sqrt(n)

    # Newey-West lag-1 HAC standard error (Bartlett kernel weight = 1 - 1/(L+1) = 0.5 for L=1)
    centered = arr - mean_v
    denom = float(np.sum(centered ** 2))
    if denom > 0 and n > 2:
        r1 = float(np.sum(centered[1:] * centered[:-1]) / denom)
        r1_clipped = max(-0.95, min(0.95, r1))
        # Newey-West variance for L=1: gamma_0 + 2 * (1 - 1/2) * gamma_1 = gamma_0 * (1 + r1)
        nw_factor = max(0.25, 1.0 + r1_clipped)
        se_hac = se_naive * math.sqrt(nw_factor)
    else:
        r1_clipped = 0.0
        se_hac = se_naive

    t_crit = float(stats.t.ppf(0.975, df=n - 1))
    ci_hac_low = mean_v - t_crit * se_hac
    ci_hac_high = mean_v + t_crit * se_hac

    if se_hac > 0:
        t_stat = mean_v / se_hac
        p_ttest = float(2.0 * stats.t.sf(abs(t_stat), df=n - 1))
    else:
        t_stat = 0.0 if mean_v == 0 else math.copysign(1e6, mean_v)
        p_ttest = 1.0 if mean_v == 0 else 0.0

    # Moving-block bootstrap (block_len=2 captures short temporal persistence)
    rng = np.random.default_rng(seed)
    boot_means = np.empty(n_boot, dtype=float)
    if n >= 6:
        block = 2
        n_blocks = int(math.ceil(n / block))
        starts = np.arange(0, n - block + 1)
        for b in range(n_boot):
            chosen = rng.choice(starts, size=n_blocks, replace=True)
            sample = np.concatenate([arr[s : s + block] for s in chosen])[:n]
            boot_means[b] = float(np.mean(sample))
    else:
        for b in range(n_boot):
            boot_means[b] = float(np.mean(rng.choice(arr, size=n, replace=True)))
    ci_boot_low, ci_boot_high = np.percentile(boot_means, [2.5, 97.5])

    if np.all(arr == 0.0):
        w_stat, p_wilcoxon = 0.0, 1.0
    else:
        try:
            w_res = stats.wilcoxon(arr, zero_method="wilcox", alternative="two-sided")
            w_stat, p_wilcoxon = float(w_res.statistic), float(w_res.pvalue)
        except Exception:
            w_stat, p_wilcoxon = None, None

    return {
        "n_scenes": n,
        "mean": round(mean_v, 4),
        "median": round(median_v, 4),
        "sd": round(sd_v, 4),
        "iqr": round(iqr_v, 4),
        "se_naive": round(se_naive, 4),
        "lag1_autocorr": round(r1_clipped, 4),
        "se_hac_lag1": round(se_hac, 4),
        "ci95_hac_low": round(ci_hac_low, 4),
        "ci95_hac_high": round(ci_hac_high, 4),
        "ci95_boot_low": round(float(ci_boot_low), 4),
        "ci95_boot_high": round(float(ci_boot_high), 4),
        "t_stat_hac": round(t_stat, 3),
        "p_value_ttest_hac": float(p_ttest),
        "wilcoxon_stat": w_stat,
        "p_value_wilcoxon": p_wilcoxon,
    }


def benjamini_hochberg_fdr(p_values: Sequence[float | None]) -> List[float | None]:
    """Compute Benjamini-Hochberg FDR-adjusted q-values preserving None positions."""
    valid_idx = [i for i, p in enumerate(p_values) if p is not None and math.isfinite(float(p))]
    out: List[float | None] = [None] * len(p_values)
    m = len(valid_idx)
    if m == 0:
        return out
    ordered = sorted(valid_idx, key=lambda i: float(p_values[i]))  # type: ignore[arg-type]
    q_vals = np.empty(m, dtype=float)
    prev = 1.0
    for rank_rev in range(m - 1, -1, -1):
        idx = ordered[rank_rev]
        rank = rank_rev + 1
        raw_q = float(p_values[idx]) * m / rank  # type: ignore[arg-type]
        prev = min(prev, raw_q)
        q_vals[rank_rev] = min(1.0, prev)
    for pos, idx in enumerate(ordered):
        out[idx] = float(q_vals[pos])
    return out


def mann_kendall_theil_sen(years: Sequence[int | float], values: Sequence[float]) -> Dict[str, Any]:
    """Run Mann-Kendall trend test and Theil-Sen slope estimator with 95% CI."""
    pts = [
        (float(yr), float(val))
        for yr, val in zip(years, values)
        if val is not None and math.isfinite(float(val))
    ]
    pts.sort(key=lambda x: x[0])
    n = len(pts)
    if n < 4:
        return {
            "n_years": n,
            "kendall_tau": None,
            "mk_s": None,
            "mk_z": None,
            "mk_p_value": None,
            "theil_sen_slope_per_yr": None,
            "theil_sen_ci95_low": None,
            "theil_sen_ci95_high": None,
        }

    x = np.array([p[0] for p in pts], dtype=float)
    y = np.array([p[1] for p in pts], dtype=float)

    s = 0
    for k in range(n - 1):
        for j in range(k + 1, n):
            diff = y[j] - y[k]
            if diff > 0:
                s += 1
            elif diff < 0:
                s -= 1

    # Tie correction for Mann-Kendall variance
    _, counts = np.unique(y, return_counts=True)
    tie_term = float(np.sum(counts * (counts - 1) * (2 * counts + 5)))
    var_s = (n * (n - 1) * (2 * n + 5) - tie_term) / 18.0
    if var_s <= 0:
        z = 0.0
        p_mk = 1.0
    else:
        if s > 0:
            z = (s - 1.0) / math.sqrt(var_s)
        elif s < 0:
            z = (s + 1.0) / math.sqrt(var_s)
        else:
            z = 0.0
        p_mk = float(2.0 * stats.norm.sf(abs(z)))

    tau_res = stats.kendalltau(x, y)
    ts_res = stats.theilslopes(y, x, alpha=0.95)
    return {
        "n_years": n,
        "kendall_tau": round(float(tau_res.statistic), 4),
        "mk_s": int(s),
        "mk_z": round(float(z), 3),
        "mk_p_value": float(p_mk),
        "theil_sen_slope_per_yr": round(float(ts_res.slope), 4),
        "theil_sen_ci95_low": round(float(ts_res.low_slope), 4),
        "theil_sen_ci95_high": round(float(ts_res.high_slope), 4),
    }


def _clustered_ols(y: np.ndarray, X: np.ndarray, clusters: np.ndarray) -> Dict[str, Any]:
    """OLS with Liang-Zeger / CR1 small-sample-corrected cluster-robust covariance."""
    n, k = X.shape
    xtx_inv = np.linalg.pinv(X.T @ X)
    beta = xtx_inv @ (X.T @ y)
    resid = y - (X @ beta)

    uniq_clusters = np.unique(clusters)
    g = len(uniq_clusters)
    meat = np.zeros((k, k), dtype=float)
    for c in uniq_clusters:
        idx = clusters == c
        xg = X[idx]
        eg = resid[idx]
        score = xg.T @ eg
        meat += np.outer(score, score)

    # CR1 finite-sample adjustment: (G / (G - 1)) * ((N - 1) / (N - k))
    if g > 1 and n > k:
        adj = (g / (g - 1.0)) * ((n - 1.0) / (n - k))
    else:
        adj = 1.0
    vcov = adj * (xtx_inv @ meat @ xtx_inv)
    se = np.sqrt(np.maximum(0.0, np.diag(vcov)))
    return {
        "beta": beta,
        "se": se,
        "vcov": vcov,
        "n_obs": n,
        "n_clusters": g,
        "df_cluster": max(1, g - 1),
    }


def estimate_did_twfe_and_event_study(
    pair_panel_df: pd.DataFrame,
    outcome_col: str,
    event_year_col: str = "event_year",
    min_rel: int = -4,
    max_rel: int = 5,
) -> Dict[str, Any]:
    """Estimate TWFE DiD and Dynamic Event Study on paired (DC - Control) annual differences.

    Expects `pair_panel_df` with one row per `(site_id, year)` where `outcome_col` is already
    the paired difference (Y_DC - Y_Control), e.g., `ddt_all = dc_delta_t_all - ctrl_delta_t_all`
    or `core_lst_diff = dc_core_lst - ctrl_core_lst`. Because each observation is already
    differenced against its matched control in the same metro & year, regressing on site fixed
    effects + calendar year fixed effects + relative-time / post-commissioning indicators is
    algebraically equivalent to a full 2-group × time TWFE DiD with site-pair clustered SEs.
    """
    df = pair_panel_df.dropna(subset=["site_id", "year", event_year_col, outcome_col]).copy()
    df["rel_year"] = df["year"].astype(int) - df[event_year_col].astype(int)
    df["post"] = (df["rel_year"] >= 0).astype(float)
    n_sites = int(df["site_id"].nunique())
    n_obs = len(df)
    if n_sites < 4 or n_obs < 20:
        return {
            "outcome": outcome_col,
            "status": "insufficient_observations",
            "n_sites": n_sites,
            "n_obs": n_obs,
        }

    # --- 1. Static Post-Commissioning TWFE DiD ---
    site_dummies = pd.get_dummies(df["site_id"], prefix="site", drop_first=False, dtype=float)
    year_dummies = pd.get_dummies(df["year"].astype(int), prefix="yr", drop_first=True, dtype=float)
    X_static = pd.concat([df[["post"]], site_dummies, year_dummies], axis=1).to_numpy(dtype=float)
    y = df[outcome_col].to_numpy(dtype=float)
    clusters = df["site_id"].to_numpy()

    res_static = _clustered_ols(y, X_static, clusters)
    beta_post = float(res_static["beta"][0])
    se_post = float(res_static["se"][0])
    df_c = res_static["df_cluster"]
    t_post = beta_post / se_post if se_post > 0 else 0.0
    p_post = float(2.0 * stats.t.sf(abs(t_post), df=df_c))
    t_crit = float(stats.t.ppf(0.975, df=df_c))

    # --- 2. Simple Paired Pre-vs-Post Within-Pair Change Check ---
    pre_means = df[df["rel_year"] < 0].groupby("site_id")[outcome_col].mean()
    post_means = df[df["rel_year"] >= 0].groupby("site_id")[outcome_col].mean()
    paired_idx = pre_means.index.intersection(post_means.index)
    if len(paired_idx) >= 3:
        diffs = (post_means.loc[paired_idx] - pre_means.loc[paired_idx]).to_numpy(dtype=float)
        t_pair = stats.ttest_rel(post_means.loc[paired_idx], pre_means.loc[paired_idx])
        try:
            w_pair = stats.wilcoxon(diffs)
            w_p = float(w_pair.pvalue)
        except Exception:
            w_p = None
        paired_summary = {
            "n_pairs_with_pre_and_post": int(len(paired_idx)),
            "mean_pre": round(float(pre_means.loc[paired_idx].mean()), 4),
            "mean_post": round(float(post_means.loc[paired_idx].mean()), 4),
            "mean_change_post_minus_pre": round(float(np.mean(diffs)), 4),
            "sd_change": round(float(np.std(diffs, ddof=1)), 4),
            "paired_t_stat": round(float(t_pair.statistic), 3),
            "paired_t_p_value": float(t_pair.pvalue),
            "wilcoxon_p_value": w_p,
        }
    else:
        paired_summary = {"n_pairs_with_pre_and_post": int(len(paired_idx))}

    # --- 3. Dynamic Event Study (binned endpoints, omitting tau = -1) ---
    rel_binned = df["rel_year"].clip(lower=min_rel, upper=max_rel)
    event_taus = [tau for tau in range(min_rel, max_rel + 1) if tau != -1]
    ev_cols = {}
    for tau in event_taus:
        ev_cols[f"tau_{tau}"] = (rel_binned == tau).astype(float).to_numpy()
    ev_df = pd.DataFrame(ev_cols, index=df.index)
    X_ev = pd.concat([ev_df, site_dummies, year_dummies], axis=1).to_numpy(dtype=float)
    res_ev = _clustered_ols(y, X_ev, clusters)

    event_study = []
    pre_indices = []
    for i, tau in enumerate(event_taus):
        b = float(res_ev["beta"][i])
        se = float(res_ev["se"][i])
        t_v = b / se if se > 0 else 0.0
        p_v = float(2.0 * stats.t.sf(abs(t_v), df=df_c))
        n_here = int((rel_binned == tau).sum())
        event_study.append(
            {
                "rel_year": tau,
                "label": f"<={min_rel}" if tau == min_rel else (f">={max_rel}" if tau == max_rel else str(tau)),
                "n_obs": n_here,
                "estimate": round(b, 4),
                "se_clustered": round(se, 4),
                "ci95_low": round(b - t_crit * se, 4),
                "ci95_high": round(b + t_crit * se, 4),
                "p_value": p_v,
            }
        )
        if tau <= -2:
            pre_indices.append(i)

    # Reference period tau = -1
    event_study.append(
        {
            "rel_year": -1,
            "label": "-1 (ref)",
            "n_obs": int((rel_binned == -1).sum()),
            "estimate": 0.0,
            "se_clustered": 0.0,
            "ci95_low": 0.0,
            "ci95_high": 0.0,
            "p_value": None,
        }
    )
    event_study.sort(key=lambda r: r["rel_year"])

    # Joint Wald F-test of pre-trends (all tau <= -2 jointly == 0)
    pre_trend_test = None
    if pre_indices:
        b_pre = res_ev["beta"][pre_indices]
        v_pre = res_ev["vcov"][np.ix_(pre_indices, pre_indices)]
        try:
            q = len(pre_indices)
            wald = float(b_pre.T @ np.linalg.pinv(v_pre) @ b_pre)
            f_stat = wald / q
            p_pre = float(stats.f.sf(f_stat, q, df_c))
            pre_trend_test = {
                "f_stat": round(f_stat, 3),
                "df1": q,
                "df2": df_c,
                "p_value": p_pre,
                "parallel_trends_plausible_p05": bool(p_pre >= 0.05),
            }
        except Exception:
            pre_trend_test = None

    return {
        "outcome": outcome_col,
        "event_year_col": event_year_col,
        "status": "success",
        "n_sites": n_sites,
        "n_obs": n_obs,
        "static_did_post": {
            "estimate": round(beta_post, 4),
            "se_clustered": round(se_post, 4),
            "ci95_low": round(beta_post - t_crit * se_post, 4),
            "ci95_high": round(beta_post + t_crit * se_post, 4),
            "t_stat": round(t_post, 3),
            "df_cluster": df_c,
            "p_value": p_post,
        },
        "paired_pre_post": paired_summary,
        "pre_trend_joint_f_test": pre_trend_test,
        "event_study": event_study,
    }


def run_driver_regression(
    df: pd.DataFrame,
    target_col: str,
    feature_cols: Sequence[str],
) -> Dict[str, Any]:
    """Fit standardized OLS with HC3 SEs, VIF diagnostics, LOO-CV R^2, and Spearman BH-FDR."""
    cols = [target_col] + list(feature_cols)
    sub = df.dropna(subset=cols).copy()
    n = len(sub)
    p = len(feature_cols)
    if n <= p + 3:
        return {"target": target_col, "status": "insufficient_observations", "n": n}

    y = sub[target_col].to_numpy(dtype=float)
    X_raw = sub[list(feature_cols)].to_numpy(dtype=float)

    # Standardize X (keep y in native physical units AND also fit standardized betas)
    x_mean = np.mean(X_raw, axis=0)
    x_sd = np.where(np.std(X_raw, axis=0, ddof=1) > 1e-12, np.std(X_raw, axis=0, ddof=1), 1.0)
    X_std = (X_raw - x_mean) / x_sd
    X = np.column_stack([np.ones(n), X_std])

    xtx_inv = np.linalg.pinv(X.T @ X)
    beta = xtx_inv @ (X.T @ y)
    y_hat = X @ beta
    resid = y - y_hat
    ss_res = float(np.sum(resid ** 2))
    ss_tot = float(np.sum((y - np.mean(y)) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0
    adj_r2 = 1.0 - (1.0 - r2) * (n - 1) / (n - p - 1)

    # Hat diagonal & HC3 robust covariance
    h = np.sum((X @ xtx_inv) * X, axis=1)
    h_clipped = np.minimum(0.99, h)
    weights_hc3 = (resid / (1.0 - h_clipped)) ** 2
    meat_hc3 = X.T @ (X * weights_hc3[:, None])
    vcov_hc3 = xtx_inv @ meat_hc3 @ xtx_inv
    se_hc3 = np.sqrt(np.maximum(0.0, np.diag(vcov_hc3)))

    # Exact Leave-One-Out CV predictions via PRESS formula: e_loo_i = e_i / (1 - h_i)
    e_loo = resid / (1.0 - h_clipped)
    press = float(np.sum(e_loo ** 2))
    r2_loo = 1.0 - press / ss_tot if ss_tot > 0 else 0.0
    rmse_loo = math.sqrt(press / n)

    # Variance Inflation Factors across standardized predictors
    corr_x = np.corrcoef(X_std, rowvar=False)
    try:
        vifs = np.diag(np.linalg.pinv(corr_x))
    except Exception:
        vifs = np.ones(p)

    # Univariate Spearman + BH FDR
    spearman_ps = []
    spearman_rs = []
    for j, col in enumerate(feature_cols):
        sp = stats.spearmanr(X_raw[:, j], y)
        spearman_rs.append(float(sp.statistic))
        spearman_ps.append(float(sp.pvalue))
    spearman_qs = benjamini_hochberg_fdr(spearman_ps)

    df_resid = n - p - 1
    f_stat = ((ss_tot - ss_res) / p) / (ss_res / df_resid) if (ss_res > 0 and df_resid > 0) else 0.0
    f_p = float(stats.f.sf(f_stat, p, df_resid))

    y_sd = float(np.std(y, ddof=1)) or 1.0
    coef_rows = []
    for j, col in enumerate(feature_cols):
        b = float(beta[j + 1])
        se = float(se_hc3[j + 1])
        t_v = b / se if se > 0 else 0.0
        p_v = float(2.0 * stats.t.sf(abs(t_v), df=df_resid))
        coef_rows.append(
            {
                "feature": col,
                "beta_per_1sd_native_unit": round(b, 4),
                "beta_standardized": round(b / y_sd, 4),
                "se_hc3": round(se, 4),
                "t_stat_hc3": round(t_v, 3),
                "p_value_hc3": p_v,
                "vif": round(float(vifs[j]), 2),
                "spearman_rho": round(spearman_rs[j], 4),
                "spearman_p": spearman_ps[j],
                "spearman_q_fdr": spearman_qs[j],
            }
        )

    return {
        "target": target_col,
        "status": "success",
        "n_obs": n,
        "n_features": p,
        "intercept": round(float(beta[0]), 4),
        "r_squared": round(r2, 4),
        "adj_r_squared": round(adj_r2, 4),
        "r_squared_loo_cv": round(r2_loo, 4),
        "rmse_loo_cv": round(rmse_loo, 4),
        "f_stat": round(f_stat, 3),
        "f_p_value": f_p,
        "coefficients": coef_rows,
    }
