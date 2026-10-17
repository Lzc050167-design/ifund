"""分散层：残差相关/风格轴/ENB/贪心选择/风险平价。"""
from __future__ import annotations

import numpy as np
from scipy.optimize import minimize


def residual_corr(ret_matrix: np.ndarray) -> tuple[np.ndarray, float]:
    """剥离 PC1（市场 beta）后的残差相关矩阵 + PC1 方差占比。"""
    x = ret_matrix - ret_matrix.mean(axis=1, keepdims=True)
    stds = x.std(axis=1, keepdims=True)
    stds[stds == 0] = 1.0
    z = x / stds
    _, s, vt = np.linalg.svd(z, full_matrices=False)
    pc1 = vt[0]
    pc1_var_ratio = float(s[0] ** 2 / np.sum(s ** 2))
    n = z.shape[0]
    resid = np.empty_like(z)
    pc1_norm = np.dot(pc1, pc1)
    for i in range(n):
        beta_i = np.dot(z[i], pc1) / pc1_norm
        resid[i] = z[i] - beta_i * pc1
    rcorr = np.corrcoef(resid)
    return rcorr, pc1_var_ratio


def style_axes(ret_matrix: np.ndarray, n_axes: int) -> tuple[np.ndarray, np.ndarray]:
    """PC2..PC(1+n_axes) 载荷矩阵（z-score 标准化）+ 各轴方差占比。"""
    x = ret_matrix - ret_matrix.mean(axis=1, keepdims=True)
    stds = x.std(axis=1, keepdims=True)
    stds[stds == 0] = 1.0
    z = x / stds
    u, s, _ = np.linalg.svd(z, full_matrices=False)
    var = s ** 2 / np.sum(s ** 2)
    load = u[:, 1:1 + n_axes].copy()
    col_std = load.std(axis=0)
    col_std[col_std == 0] = 1.0
    load = (load - load.mean(axis=0)) / col_std
    return load, var[1:1 + n_axes]


def enb(corr: np.ndarray) -> float:
    """有效下注数（特征值熵指数）。"""
    ev = np.linalg.eigvalsh(corr)
    ev = ev[ev > 1e-10]
    p = ev / ev.sum()
    return float(np.exp(-np.sum(p * np.log(p))))


def greedy_select(quality: np.ndarray, rcorr: np.ndarray, k: int, lam: float,
                  companies: list[str], max_per_company: int,
                  axes: np.ndarray | None = None, mu: float = 0.0) -> list[int]:
    """贪心选择：综合分 = q01 - lam*残差相关 + mu*风格边际覆盖。"""
    n = len(quality)
    q_min, q_max = quality.min(), quality.max()
    q01 = (quality - q_min) / (q_max - q_min + 1e-9)
    selected: list[int] = [int(np.argmax(q01))]
    comp_count: dict[str, int] = {companies[selected[0]]: 1}

    for _ in range(k - 1):
        best_val = -np.inf
        best_i = -1
        cur_axes = axes[selected] if axes is not None else None
        for i in range(n):
            if i in selected:
                continue
            comp = companies[i]
            if comp_count.get(comp, 0) >= max_per_company:
                continue
            avg_corr = float(np.mean(rcorr[i, selected]))
            val = q01[i] - lam * avg_corr
            if axes is not None and cur_axes is not None and mu > 0:
                lo = cur_axes.min(axis=0)
                hi = cur_axes.max(axis=0)
                cand = axes[i]
                ext = np.clip(cand - hi, 0, None) + np.clip(lo - cand, 0, None)
                val += mu * float(ext.sum())
            if val > best_val:
                best_val = val
                best_i = i
        if best_i < 0:
            break
        selected.append(best_i)
        comp_count[companies[best_i]] = comp_count.get(companies[best_i], 0) + 1
    return selected


def _project_capped(values: np.ndarray, cap: float) -> np.ndarray:
    lo, hi = float(values.min() - 1), float(values.max())
    for _ in range(100):
        middle = (lo + hi) / 2
        if np.clip(values - middle, 0, cap).sum() > 1:
            lo = middle
        else:
            hi = middle
    return np.clip(values - (lo + hi) / 2, 0, cap)


def risk_parity(ret_matrix: np.ndarray, wmax: float, iters: int = 500,
                *, diagnostics: bool = False):
    """Constrained ERC with an explicit bounded inverse-volatility fallback."""
    matrix = np.asarray(ret_matrix, dtype=float)
    if matrix.ndim != 2 or matrix.shape[1] < 2 or not np.isfinite(matrix).all():
        raise ValueError('风险模型需要完整、有限的收益率矩阵')
    size = matrix.shape[0]
    if size == 0 or not np.isfinite(wmax) or not 0 < wmax <= 1 or size * wmax < 1 - 1e-12:
        raise ValueError('持仓数量不足以满足单基金权重上限')
    cov = np.atleast_2d(np.cov(matrix))
    scale = max(float(np.trace(cov)) / size, 1e-12)
    cov = cov / scale + np.eye(size) * 1e-8
    inverse = 1 / np.sqrt(np.diag(cov))
    initial = _project_capped(inverse / inverse.sum(), wmax)

    def objective(weights):
        contributions = weights * (cov @ weights)
        risk = max(float(contributions.sum()), 1e-15)
        return float(np.square(contributions / risk - 1 / size).sum())

    fit = minimize(objective, initial, method='SLSQP', bounds=[(0, wmax)] * size,
                   constraints=[{'type': 'eq', 'fun': lambda weights: weights.sum() - 1}],
                   options={'maxiter': iters, 'ftol': 1e-12})
    valid = fit.success and np.isfinite(fit.x).all() and abs(fit.x.sum() - 1) < 1e-8
    weights = _project_capped(fit.x, wmax) if valid else initial
    if not np.isfinite(weights).all() or abs(weights.sum() - 1) > 1e-8 or weights.max() > wmax + 1e-10:
        raise ValueError('风险权重未通过约束校验')
    meta = {'method': 'bounded_erc' if valid else 'bounded_inverse_volatility',
            'fallback': not valid, 'objective': objective(weights), 'solver_message': str(fit.message)}
    return (weights, meta) if diagnostics else weights
