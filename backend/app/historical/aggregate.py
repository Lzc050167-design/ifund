"""Shared aggregation of completed historical intervals."""
from __future__ import annotations


def aggregate_intervals(results: list[dict]) -> dict:
    """Never publish a full-period return or excess with missing intervals or benchmarks."""
    completed = [r for r in results if r.get("portfolio_return_pct") is not None]
    bench_completed = [r for r in completed if r.get("benchmark_return_pct") is not None]
    incomplete = [r for r in results
                  if r.get('error') or (r.get('sell_date') and r.get('portfolio_return_pct') is None)]

    total_ret = 1.0
    bench_total = 1.0
    for r in completed:
        total_ret *= (1 + r["portfolio_return_pct"] / 100)
    for r in bench_completed:
        bench_total *= (1 + r["benchmark_return_pct"] / 100)

    wins = sum(1 for r in bench_completed if (r.get("excess_pct") or 0) > 0)
    valid_total = bool(completed) and not incomplete
    valid_benchmark = valid_total and len(bench_completed) == len(completed)

    return {
        "total_return_pct": round((total_ret - 1) * 100, 2) if valid_total else None,
        "benchmark_total_pct": round((bench_total - 1) * 100, 2) if valid_benchmark else None,
        "excess_total_pct": round((total_ret - bench_total) * 100, 2) if valid_benchmark else None,
        "win_rate": f"{wins}/{len(bench_completed)}",
        "rounds": len(completed),
        "incomplete_rounds": len(incomplete),
    }
