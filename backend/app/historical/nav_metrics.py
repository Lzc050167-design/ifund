"""批量从 fund_nav 计算时点指标（Sharpe / 最大回撤 / 收益率 / 动量）。

对给定买入日期，一次性加载 3 年窗口内所有基金 NAV，按 fund_code 分组后
用 numpy 向量化计算。避免逐基金查询（10k 基金 × 5 日期 = 50k 次查询太慢）。
"""
from __future__ import annotations

import datetime

import numpy as np

from app import db as database
from app.common.validation import confirmed_date
from app.fund_nav.crud import nav_crud

TRADING_DAYS_PER_YEAR = 244


def _sharpe_and_drawdown(navs: np.ndarray) -> tuple[float, float]:
    if len(navs) < 20:
        return 0.0, 0.0
    rets = np.diff(navs) / navs[:-1]
    mean = rets.mean()
    std = rets.std(ddof=1)
    annual_return = mean * TRADING_DAYS_PER_YEAR
    annual_vol = std * np.sqrt(TRADING_DAYS_PER_YEAR)
    sharpe = annual_return / annual_vol if annual_vol > 1e-9 else 0.0
    peak = np.maximum.accumulate(navs)
    dd = (navs - peak) / peak
    max_dd = float(-dd.min())
    return round(float(sharpe), 4), round(max_dd, 4)


def _momentum(navs: np.ndarray) -> float:
    n = len(navs)
    if n < 2:
        return 0.0
    def ret(days):
        if n > days:
            return navs[-1] / navs[-1 - days] - 1.0
        return navs[-1] / navs[0] - 1.0
    return 0.5 * ret(21) + 0.3 * ret(63) + 0.2 * ret(126)


def compute_metrics(buy_date: str, lookback_years: int = 3) -> dict[str, dict]:
    """返回 {fund_code: {sharpe_1y, sharpe_3y, max_drawdown_1y, max_drawdown_3y,
    return_1y, momentum, nav_on_date, days}}。"""
    confirmed_date(buy_date)
    start_date = (datetime.date.fromisoformat(buy_date) - datetime.timedelta(days=365 * lookback_years)).isoformat()
    codes = sorted({r['fund_code'] for r in database.select('fund_nav', {'select': 'DISTINCT fund_code'})})
    results: dict[str, dict] = {}
    for code in codes:
        series, _basis = nav_crud.return_series(code, as_of=buy_date)
        nav_list = [value for day, value in series if day >= start_date]
        n = len(nav_list)
        if n < 60:
            continue
        navs = np.array(nav_list, dtype=np.float64)

        sharpe_3y, mdd_3y = _sharpe_and_drawdown(navs)
        nav_1y = navs[-244:] if n >= 244 else navs
        sharpe_1y, mdd_1y = _sharpe_and_drawdown(nav_1y)

        return_1y = float(navs[-1] / nav_1y[0] - 1.0) if len(nav_1y) > 1 else 0.0
        mom = _momentum(navs)

        results[code] = {
            "sharpe_1y": round(sharpe_1y, 4),
            "sharpe_3y": sharpe_3y,
            "max_drawdown_1y": mdd_1y,
            "max_drawdown_3y": mdd_3y,
            "return_1y": round(return_1y, 4),
            "momentum": round(mom, 4),
            "nav_on_date": float(navs[-1]),
            "days": n,
        }
    return results


def get_nav_on_dates(codes: list[str], dates: list[str]) -> dict[str, dict[str, float]]:
    """Return exact-date total-return index values using one basis per fund."""
    if not codes or not dates:
        return {}
    wanted = set(dates)
    return {code: {day: value for day, value in nav_crud.return_series(code, as_of=max(dates))[0]
                   if day in wanted} for code in codes}


def get_nav_on_or_before(codes: list[str], target_date: str) -> dict[str, tuple[str, float]]:
    """Return each fund's latest available total-return index at the requested date."""
    result = {}
    for code in codes:
        series, _basis = nav_crud.return_series(code, as_of=target_date)
        if series:
            result[code] = series[-1]
    return result


def interval_returns(funds: list[dict], buy_date: str, sell_date: str) -> tuple[list[dict], float | None]:
    """Value both endpoints on one return index; incomplete funds invalidate the whole interval."""
    confirmed_date(buy_date)
    confirmed_date(sell_date)
    if sell_date <= buy_date:
        raise ValueError('卖出日期必须晚于买入日期')
    results = []
    total = 0.0
    complete = bool(funds)
    for fund in funds:
        series, basis = nav_crud.return_series(fund['code'], as_of=sell_date, start_at=buy_date)
        before_buy = [(day, value) for day, value in series if day <= buy_date]
        buy = before_buy[-1] if before_buy else None
        sell = series[-1] if series else None
        reason = None
        if not buy or not sell:
            reason = '缺少覆盖整个持有期的统一收益序列：' + basis
        elif any((datetime.date.fromisoformat(target) - datetime.date.fromisoformat(point[0])).days > 7
                 for target, point in [(buy_date, buy), (sell_date, sell)]):
            reason = '端点收益数据超过七天未更新'
        ret = None if reason else sell[1] / buy[1] - 1
        if ret is None:
            complete = False
        else:
            total += fund['weight'] * ret
        results.append({'code': fund['code'], 'name': fund['name'], 'weight': fund['weight'],
                        'cluster': fund.get('cluster_label', ''),
                        'return_pct': round(ret * 100, 2) if ret is not None else None,
                        'reason': reason, 'return_source': basis, 'buy_nav_date': buy[0] if buy else None,
                        'sell_nav_date': sell[0] if sell else None})
    results.sort(key=lambda row: row['return_pct'] if row['return_pct'] is not None else -float('inf'), reverse=True)
    return results, round(total * 100, 2) if complete else None
