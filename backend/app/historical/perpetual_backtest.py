"""永续组合 + Resonance 择时联合回测。

每个买点用永续引擎选基(as_of=买日)，满仓持有到卖点，计算复合收益。
"""
from __future__ import annotations

from app.historical.backtest import fetch_trade_pairs, _fetch_510300_prices
from app.historical.aggregate import aggregate_intervals
from app.historical.nav_metrics import interval_returns
from app.perpetual.api.router import build_result


def run_perpetual_backtest(pairs: list[dict] | None = None,
                           codes: list[str] | None = None,
                           on_progress=None) -> dict:
    # Sequential calculation stages retain named intermediate values for auditability.
    # pylint: disable=too-many-locals
    """对每个交易对：永续选基 → 持有期收益 → 复合。"""
    if pairs is None:
        pairs = fetch_trade_pairs()

    all_dates = []
    for p in pairs:
        all_dates.append(p["buy"])
        if p.get("sell"):
            all_dates.append(p["sell"])
    bench_prices = _fetch_510300_prices(all_dates)

    results = []
    for idx, pair in enumerate(pairs):
        buy_date = pair["buy"]
        sell_date = pair.get("sell")
        if on_progress:
            on_progress(idx, len(pairs), f"永续选基 {buy_date} ...")

        result = build_result(codes=codes, as_of=buy_date)
        if "error" in result:
            results.append({"buy_date": buy_date, "sell_date": sell_date,
                            "error": result["error"]})
            continue

        holdings = result["holdings"]

        if not sell_date:
            results.append({
                "buy_date": buy_date, "sell_date": None,
                "funds": [{"code": h["code"], "name": h["name"],
                           "weight": h["weight"]} for h in holdings],
                "portfolio_return_pct": None,
                "benchmark_return_pct": None,
                "note": "持有中",
            })
            continue

        fund_results, portfolio_ret = interval_returns(holdings, buy_date, sell_date)

        bp = bench_prices.get(buy_date) or pair.get("buy_price")
        sp = bench_prices.get(sell_date) or pair.get("sell_price")
        benchmark_ret = round((sp / bp - 1.0) * 100, 2) if bp and sp and bp > 0 else None

        results.append({
            "buy_date": buy_date,
            "sell_date": sell_date,
            "funds": fund_results,
            "portfolio_return_pct": portfolio_ret,
            "error": "持有期收益数据不完整，未计入汇总" if portfolio_ret is None else None,
            "benchmark_return_pct": benchmark_ret,
            "excess_pct": round(portfolio_ret - benchmark_ret, 2)
            if benchmark_ret is not None and portfolio_ret is not None else None,
        })

    aggregate = aggregate_intervals(results)
    aggregate.update(capital=1000000, final_value=(round(1000000 * (1 + aggregate['total_return_pct'] / 100), 0)
                                                   if aggregate['total_return_pct'] is not None else None))

    return {"trades": results, "aggregate": aggregate}
