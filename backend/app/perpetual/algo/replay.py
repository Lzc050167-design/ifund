"""定期重筛回放：当前候选池历史模拟；次日收盘执行，连续份额与现金记账。"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

import numpy as np

from app.common.validation import confirmed_date
from . import diversify, loader, pipeline
from .params import ALGORITHM_VERSION, TARGET_HOLDINGS, WMAX


def _share_key(name: str) -> str:
    return re.sub(r"[A-Za-z]+$", "", name).strip()


def _anchors(start: str, step_months: int, end: str) -> list[str]:
    if not isinstance(step_months, int) or not 1 <= step_months <= 120:
        raise ValueError('step_months 必须为 1~120 的整数')
    t = datetime.strptime(start, "%Y-%m-%d").date()
    cutoff = date.fromisoformat(end)
    out = []
    while t <= cutoff:
        out.append(t.isoformat())
        m = t.month - 1 + step_months
        y = t.year + m // 12
        m = m % 12 + 1
        d = min(t.day, 28)
        t = date(y, m, d)
    return out


def _select_at(anchor: str, universe: list[dict], _nav_by_code: dict,
               tenure_now: dict, holdings_now: dict,
               keep_rank: int) -> dict:
    nav_at = {f['code']: loader.load_nav_series(f['code'], anchor) for f in universe}
    gap = (date.today() - datetime.strptime(anchor, "%Y-%m-%d").date()).days
    tenure_at = {c: max(0, d - gap) for c, d in tenure_now.items()}
    holdings_at = {}
    cutoff = loader.latest_disclosed_quarter(anchor)
    for code, qh in holdings_now.items():
        holdings_at[code] = {q: h for q, h in qh.items() if q <= cutoff}
    shortlist_extra = max(0, keep_rank - TARGET_HOLDINGS)
    return pipeline.run(universe, nav_at, tenure_at, holdings_at,
                        as_of=anchor, shortlist_extra=shortlist_extra)


def _rebalance(prev_codes: list[str], fresh: list[dict], shortlist: list[dict],
               keep_rank: int, max_replace: int) -> tuple[list[str], list[dict]]:
    fresh_codes = [h["code"] for h in fresh]
    sl_codes = [s["code"] for s in shortlist[:max(0, keep_rank - len(fresh))]]
    safe_set = set(fresh_codes + sl_codes)
    kept = list(prev_codes)
    dropped = []
    for code in prev_codes:
        if code in safe_set:
            continue
        if any(_share_key(h["name"]) == _share_key(code) for h in fresh):
            continue
        dropped.append(code)
    q01_map = {h["code"]: h.get("q01", 0) for h in fresh}
    q01_map.update({s["code"]: s.get("q01", 0) for s in shortlist})
    dropped.sort(key=lambda c: q01_map.get(c, 0))
    swaps = []
    n_replace = min(len(dropped), max_replace)
    candidates = [c for c in fresh_codes + sl_codes if c not in kept]
    for i in range(n_replace):
        out_code = dropped[i]
        in_code = candidates[i] if i < len(candidates) else None
        if in_code:
            kept[kept.index(out_code)] = in_code
            swaps.append({"out": out_code, "in": in_code})
        else:
            kept.remove(out_code)
            swaps.append({"out": out_code, "in": None})
    return kept, swaps


def _weights_at(codes: list[str], nav_by_code: dict, anchor: str) -> np.ndarray:
    t = datetime.strptime(anchor, "%Y-%m-%d").date()
    start = (t - timedelta(days=3 * 365)).isoformat()
    series = {}
    for code in codes:
        full = nav_by_code.get(code) or []
        win = [(d, v) for d, v in full if start <= d <= anchor]
        if win:
            series[code] = win
    valid = [c for c in codes if c in series and len(series[c]) > 100]
    if len(valid) != len(codes) or len(valid) * WMAX < 1:
        raise ValueError('持仓历史不足或无法满足权重上限，保留原持仓')
    all_dates = sorted(set.intersection(*(
        {d for d, _ in series[c]} for c in valid)))
    if len(all_dates) < 100:
        raise ValueError('共同收益率历史不足，保留原持仓')
    navmap_list = []
    for c in valid:
        nm = dict(series[c])
        navmap_list.append([nm[d] for d in all_dates])
    mat = np.array(navmap_list, dtype=np.float64)
    rets = np.diff(mat, axis=1) / mat[:, :-1]
    w = diversify.risk_parity(rets, WMAX)
    full_w = np.zeros(len(codes))
    for i, c in enumerate(codes):
        if c in valid:
            full_w[i] = w[valid.index(c)]
    s = full_w.sum()
    return full_w / s if s > 0 else np.ones(len(codes)) / len(codes)


def simulate(nav_by_code: dict, schedules: list[dict], start: str, end: str,
             fee_rate: float = 0.0) -> tuple[list[tuple[str, float]], list[dict]]:
    """Continuous units/cash accounting. Signals execute at the next observed trading close."""
    if not 0 <= fee_rate < 1:
        raise ValueError('fee_rate 超出范围')
    prices = {code: dict(series) for code, series in nav_by_code.items()}
    days = sorted({day for series in nav_by_code.values() for day, _ in series if start <= day <= end})
    pending = sorted(schedules, key=lambda event: event['signal_date'])
    units, cash, index = {}, 1.0, 0
    curve, events = [], []
    for day in days:
        if any(day not in prices[code] or not np.isfinite(prices[code][day]) or prices[code][day] <= 0
               for code in units):
            raise ValueError(f'{day} 持仓收益指数缺失，无法可靠估值；已停止回放')
        value = cash + sum(amount * prices[code][day] for code, amount in units.items())
        while index < len(pending) and pending[index]['signal_date'] < day:
            event = pending[index]
            index += 1
            if event.get('error'):
                events.append({**event, 'execution_date': None, 'action': 'hold_previous_or_cash'})
                continue
            codes, weights = event['codes'], np.asarray(event['weights'], dtype=float)
            bad_weights = not np.isfinite(weights).all() or (weights < 0).any() or abs(weights.sum() - 1) > 1e-8
            if not codes or len(codes) != len(weights) or len(set(codes)) != len(codes) or bad_weights:
                raise ValueError('回放权重无效')
            if any(day not in prices.get(code, {}) or not np.isfinite(prices[code][day])
                   or prices[code][day] <= 0 for code in codes):
                events.append({**event, 'execution_date': None, 'action': 'hold_missing_entry_price'})
                continue
            target = dict(zip(codes, weights, strict=True))
            current = {code: amount * prices[code][day] for code, amount in units.items()}
            # Solve post-fee wealth because turnover itself depends on that wealth.
            after = value
            for _ in range(100):
                turnover = sum(abs(after * target.get(code, 0) - current.get(code, 0))
                               for code in set(target) | set(current))
                updated = value - fee_rate * turnover
                if abs(updated - after) < 1e-12:
                    break
                after = updated
            value = updated
            units = {code: value * weight / prices[code][day] for code, weight in target.items() if weight > 0}
            cash = 0.0
            events.append({**event, 'execution_date': day, 'action': 'rebalance', 'turnover': float(turnover)})
        curve.append((day, float(value)))
    return curve, events


def run_replay(codes: list[str] | None = None, start: str = "2024-01-01",
               step_months: int = 6, keep_rank: int = 20,
               max_replace: int = 3, as_of: str | None = None) -> dict:
    """定期重筛回放主入口。"""
    if not isinstance(keep_rank, int) or not TARGET_HOLDINGS <= keep_rank <= 200:
        raise ValueError('keep_rank 超出范围')
    if not isinstance(max_replace, int) or not 0 <= max_replace <= TARGET_HOLDINGS:
        raise ValueError('max_replace 超出范围')
    end = date.today().isoformat() if as_of is None else confirmed_date(as_of)
    if confirmed_date(start) > end:
        raise ValueError('回放起点不能晚于截止日')
    anchors = _anchors(start, step_months, end)
    if len(anchors) < 2:
        return {"error": "锚点不足（start 太近或 step_months 太大）"}
    universe = loader.load_universe(codes)
    nav_by_code = {f["code"]: loader.load_nav_series(f["code"], anchors[0], include_future=True)
                   for f in universe}
    tenure_now = {f["code"]: loader.current_tenure_days(f["code"])
                  for f in universe}
    holdings_now = {f["code"]: loader.load_quarter_holdings(f["code"])
                    for f in universe}
    schedules, turnover, prev_codes = [], [], []
    for anchor in anchors:
        result = _select_at(anchor, universe, nav_by_code, tenure_now, holdings_now, keep_rank)
        note, swaps = result.get('error'), []
        if not note:
            fresh, shortlist = result.get('holdings', []), result.get('_shortlist', [])
            current, swaps = (_rebalance(prev_codes, fresh, shortlist, keep_rank, max_replace)
                              if prev_codes else ([row['code'] for row in fresh], []))
            try:
                weights = _weights_at(current, {code: loader.load_nav_series(code, anchor) for code in current}, anchor)
                next_day = min((day for series in nav_by_code.values() for day, _ in series if anchor < day <= end),
                               default=None)
                if next_day is None or any(next_day not in dict(nav_by_code.get(code, [])) for code in current):
                    raise ValueError('下一交易日缺少入场价格，保留此前持仓')
                schedules.append({'signal_date': anchor, 'codes': current, 'weights': weights.tolist()})
                prev_codes = current
            except ValueError as exc:
                note = str(exc)
        if note:
            schedules.append({'signal_date': anchor, 'error': note})
        turnover.append({'anchor': anchor, 'kept': len(prev_codes), 'swaps': swaps, 'note': note})
    try:
        stitched, execution_events = simulate(nav_by_code, schedules, start, end)
        first = next((event for event in schedules if 'codes' in event), None)
        bh_curve, _ = simulate(nav_by_code, [first] if first else [], start, end)
    except ValueError as exc:
        return {'error': str(exc), 'turnover': turnover}

    def _curve_stats(curve: list[tuple[str, float]]) -> dict:
        if len(curve) < 2:
            return {"curve": [], "max_drawdown": 0, "annual_return": 0,
                    "annual_vol": 0, "sharpe": 0}
        navs = np.array([v for _, v in curve])
        dates = [d for d, _ in curve]
        peak = np.maximum.accumulate(navs)
        dd = (navs - peak) / peak
        first_d = datetime.strptime(dates[0], "%Y-%m-%d").date()
        last_d = datetime.strptime(dates[-1], "%Y-%m-%d").date()
        span = max((last_d - first_d).days, 1)
        ann_ret = float(navs[-1] ** (365.25 / span) - 1)
        daily_rets = np.diff(navs) / navs[:-1]
        ppy = len(daily_rets) * 365.25 / span
        ann_vol = float(daily_rets.std() * np.sqrt(ppy))
        sharpe = ann_ret / ann_vol if ann_vol > 0 else 0.0
        return {
            "curve": [{"date": dates[i], "nav": round(float(navs[i]), 6),
                       "drawdown": round(float(dd[i]), 6)}
                      for i in range(len(dates))],
            "max_drawdown": round(float(dd.min()), 6),
            "annual_return": round(ann_ret, 6),
            "annual_vol": round(ann_vol, 6),
            "sharpe": round(sharpe, 4),
        }

    return {
        "meta": {"start": start, "as_of": end, "step_months": step_months,
                 "keep_rank": keep_rank, "max_replace": max_replace,
                 "anchors": anchors, "algorithm_version": ALGORITHM_VERSION, "fee_rate": 0,
                 "execution": "next_observed_trading_close", "return_basis": "provider_total_return",
                 "simulation_kind": "current_universe_historical_simulation",
                 "limitations": "当前候选池/经理任期近似，存在幸存者偏差；默认未计手续费和申赎延迟"},
        "replay": _curve_stats(stitched),
        "buyhold": _curve_stats(bh_curve),
        "turnover": turnover,
        "execution_events": execution_events,
    }
