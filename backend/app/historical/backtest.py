"""Resonance 交易对收益计算：ifund 选基 + Resonance 择时的组合回测。"""
from __future__ import annotations

import json
import urllib.request

from app.historical.aggregate import aggregate_intervals
from app.historical.nav_metrics import interval_returns
from app.historical.screen import screen_at_date

RESONANCE_API = "http://localhost:8001/api/resonance/trades?code=510300"

def _fetch_510300_prices(dates: list[str]) -> dict[str, float]:
    """从腾讯行情 API 拉取 510300 日线收盘价。"""
    if not dates:
        return {}
    sorted_dates = sorted(dates)
    start = sorted_dates[0][:8] + "01"
    end = sorted_dates[-1]
    url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
           f"?param=sh510300,day,{start},{end},640,qfq")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        klines = data.get("data", {}).get("sh510300", {}).get("qfqday") or []
        price_by_date = {}
        for k in klines:
            price_by_date[k[0]] = float(k[2])
        result = {}
        for d in dates:
            if d in price_by_date:
                result[d] = price_by_date[d]
            else:
                available = [dt for dt in sorted(price_by_date.keys()) if dt <= d]
                if available:
                    result[d] = price_by_date[available[-1]]
        return result
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def fetch_trade_pairs() -> list[dict]:
    """从 Resonance 拉取真实交易对；服务失败或空数据明确报错。"""
    try:
        req = urllib.request.Request(RESONANCE_API, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        trades = data.get("trades", [])
        pairs = []
        i = 0
        while i < len(trades):
            if trades[i]["action"] == "BUY":
                buy_date = trades[i]["date"]
                buy_price = trades[i]["price"]
                sell_date = None
                sell_price = None
                if i + 1 < len(trades) and trades[i + 1]["action"] == "SELL":
                    sell_date = trades[i + 1]["date"]
                    sell_price = trades[i + 1]["price"]
                    i += 2
                else:
                    i += 1
                pairs.append({
                    "buy": buy_date, "sell": sell_date,
                    "buy_price": buy_price, "sell_price": sell_price,
                })
            else:
                i += 1
        if pairs:
            return pairs
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError('Resonance 服务不可用或响应无效，未使用示例交易替代') from exc
    raise RuntimeError('Resonance 未返回可用交易，无法回测')


def run_backtest(pairs: list[dict] | None = None, top_n: int | None = None,
                 preset_filters: dict | None = None, on_progress=None) -> dict:
    # Sequential calculation stages retain named intermediate values for auditability.
    # pylint: disable=too-many-locals
    """对每个交易对执行筛选 + 收益计算。

    on_progress: callable(idx, total, msg) 进度回调。
    返回 {"trades": [...], "aggregate": {...}}。
    """
    if pairs is None:
        pairs = fetch_trade_pairs()

    all_dates = []
    for p in pairs:
        all_dates.append(p["buy"])
        if p.get("sell"):
            all_dates.append(p["sell"])
    bench_prices = _fetch_510300_prices(all_dates)
    for p in pairs:
        if not p.get("buy_price") and p["buy"] in bench_prices:
            p["buy_price"] = bench_prices[p["buy"]]
        if p.get("sell") and not p.get("sell_price") and p["sell"] in bench_prices:
            p["sell_price"] = bench_prices[p["sell"]]

    results = []
    for idx, pair in enumerate(pairs):
        buy_date = pair["buy"]
        sell_date = pair.get("sell")
        if on_progress:
            on_progress(idx, len(pairs), f"筛选 {buy_date} ...")

        screen = screen_at_date(buy_date, top_n=top_n, preset_filters=preset_filters)
        if not screen:
            results.append({
                "buy_date": buy_date, "sell_date": sell_date,
                "error": "筛选失败：数据不足",
            })
            continue

        funds = screen["funds"]

        if not sell_date:
            fund_results = []
            for f in funds:
                code = f["code"]
                fund_results.append({
                    "code": code, "name": f["name"], "weight": f["weight"],
                    "cluster": f.get("cluster_label", ""),
                    "return_pct": None,
                })
            results.append({
                "buy_date": buy_date, "sell_date": None,
                "quarter": screen["quarter"],
                "stats": screen["stats"],
                "funds": fund_results,
                "portfolio_return_pct": None,
                "benchmark_return_pct": None,
                "note": "持有中（无卖出日期）",
            })
            continue

        fund_results, portfolio_ret = interval_returns(funds, buy_date, sell_date)

        benchmark_ret = None
        bp = pair.get("buy_price")
        sp = pair.get("sell_price")
        if bp and sp and bp > 0:
            benchmark_ret = round((sp / bp - 1.0) * 100, 2)


        results.append({
            "buy_date": buy_date,
            "sell_date": sell_date,
            "quarter": screen["quarter"],
            "stats": screen["stats"],
            "funds": fund_results,
            "portfolio_return_pct": portfolio_ret,
            "error": "持有期收益数据不完整，未计入汇总" if portfolio_ret is None else None,
            "benchmark_return_pct": benchmark_ret,
            "excess_pct": round(portfolio_ret - benchmark_ret, 2)
            if benchmark_ret is not None and portfolio_ret is not None else None,
        })

    aggregate = aggregate_intervals(results)

    return {"trades": results, "aggregate": aggregate}
