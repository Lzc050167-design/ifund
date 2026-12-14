"""净值/累计收益率数据访问（增量）。"""
from __future__ import annotations

import datetime
import math

from app import db as database


def latest_trade_date() -> str:
    """≤今天的最近交易日；无则今天。

    交易日历预填整年（含未来交易日），不能直接取最大日期，否则会拿到
    年底这类未来日期，污染 fund_details.trade_date 并使「按交易日过期」判据失效。
    """
    today = datetime.date.today().isoformat()
    row = database.select_one(
        "trade_dates", {"trade_date": f"lte.{today}", "order": "trade_date.desc"})
    return row["trade_date"] if row else today


def stored_latest(code: str, table: str):
    """某基金在指定表中已存的最新 trade_date。"""
    row = database.select_one(table, {"fund_code": f"eq.{code}", "order": "trade_date.desc"})
    return row["trade_date"] if row else None


def insert_rows(table: str, rows: list[dict]) -> None:
    """批量插入增量行（空则跳过）。"""
    if rows:
        database.batch_insert(table, rows)


def unit_nav_on(code: str, date: str) -> tuple[str, float] | None:
    """某基金 ``date`` 当日或之前最近一个交易日的 ``(trade_date, 单位净值)``；无则 None。

    份额折算（金额 ÷ 净值）必须用**单位净值 nav**——累计净值 acc_nav 含分红会高估份额。
    用户填的交易日可能是非交易日/停牌日，故取 ``trade_date <= date`` 的最近一条。
    """
    row = database.select_one("fund_nav", [
        ("fund_code", f"eq.{code}"),
        ("trade_date", f"lte.{date}"),
        ("order", "trade_date.desc"),
    ])
    if row and row.get("nav") is not None:
        return row["trade_date"], row["nav"]
    return None


def latest_unit_nav(code: str) -> tuple[str, float] | None:
    """某基金最新一个交易日的 ``(trade_date, 单位净值)``；无则 None（合成当前市值用）。"""
    row = database.select_one("fund_nav", [
        ("fund_code", f"eq.{code}"),
        ("trade_date", f"lte.{datetime.date.today().isoformat()}"),
        ("order", "trade_date.desc"),
    ])
    if row and row.get("nav") is not None:
        return row["trade_date"], row["nav"]
    return None


def return_series(code: str, as_of: str | None = None, start_at: str | None = None,
                  *, minimum_coverage: tuple[str, int] | None = None
                  ) -> tuple[list[tuple[str, float]], str]:
    """Use one return basis, preferring daily data when a daily coverage requirement is supplied."""
    today = as_of or datetime.date.today().isoformat()
    if minimum_coverage is not None:
        return _returns_with_daily_coverage(code, today, *minimum_coverage)
    cumulative = _history_rows('fund_cum_return', code, today)
    if len(cumulative) >= 2:
        series, basis = _cumulative_growth_series(cumulative)
        if not series or start_at is None or cumulative[0]['trade_date'] <= start_at:
            return series, basis
    return _daily_growth_series(_history_rows('fund_nav', code, today))


def _history_rows(table: str, code: str, end: str, start: str | None = None) -> list[dict]:
    params = [('fund_code', f'eq.{code}'), ('trade_date', f'lte.{end}'), ('order', 'trade_date.asc')]
    if start is not None:
        params.append(('trade_date', f'gte.{start}'))
    return database.select(table, params)


def _returns_with_daily_coverage(code: str, end: str, start: str, minimum: int
                                 ) -> tuple[list[tuple[str, float]], str]:
    daily, daily_basis = _daily_growth_series(_history_rows('fund_nav', code, end, start))
    if len(daily) >= minimum:
        return daily, daily_basis

    cumulative = _history_rows('fund_cum_return', code, end, start)
    if len(cumulative) >= max(2, minimum):
        first = datetime.date.fromisoformat(cumulative[0]['trade_date'])
        last = datetime.date.fromisoformat(cumulative[-1]['trade_date'])
        # Four points per calendar week on average allows for holidays and rejects chart sampling.
        if len(cumulative) * 7 >= ((last - first).days + 1) * 4:
            series, basis = _cumulative_growth_series(cumulative)
            if series:
                return series, basis
    return daily, daily_basis


def _cumulative_growth_series(rows: list[dict]) -> tuple[list[tuple[str, float]], str]:
    if any(row.get('cum_return') is None or not math.isfinite(row['cum_return']) or row['cum_return'] <= -100
           for row in rows):
        return [], 'unavailable_invalid_cumulative_return'
    return [(row['trade_date'], 1 + row['cum_return'] / 100) for row in rows], 'provider_cumulative_return'


def _daily_growth_series(rows: list[dict]) -> tuple[list[tuple[str, float]], str]:
    if len(rows) < 2 or any(r.get('daily_return') is None or not math.isfinite(r['daily_return'])
                            or r['daily_return'] <= -100 for r in rows[1:]):
        return [], 'unavailable_missing_total_return'
    index = 1.0
    result = [(rows[0]['trade_date'], index)]
    for row in rows[1:]:
        index *= 1 + row['daily_return'] / 100
        if not math.isfinite(index) or index <= 0:
            return [], 'unavailable_invalid_total_return'
        result.append((row['trade_date'], index))
    return result, 'provider_daily_growth_chain'


def ytd_return(code: str) -> float | None:
    """Year-to-date return from a consistent total-return index."""
    cutoff = f'{datetime.date.today().year - 1}-12-31'
    series, _basis = return_series(code)
    previous = [(day, value) for day, value in series if day <= cutoff]
    if not previous or not series or series[-1][0] <= cutoff:
        return None
    return round((series[-1][1] / previous[-1][1] - 1) * 100, 4)


def recent_series(code: str, limit: int = 120) -> list[float]:
    """Recent total-return index values, or empty when the basis is unavailable."""
    return [value for _, value in recent_series_dated(code, limit)]


def recent_series_dated(code: str, limit: int = 120) -> list[tuple[str, float]]:
    """Dated research series; unit NAV remains reserved for trade accounting."""
    values, _basis = return_series(code)
    return values[-limit:]
