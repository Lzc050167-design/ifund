"""CLI: AI 定性分析批量执行。"""
from __future__ import annotations

import json
import sys
import time


def cmd_ai_batch(args) -> None:
    """批量 AI 定性分析。

    用法：
        ifund ai-analyze batch --codes 015383,002451
        ifund ai-analyze batch --preset 1   # 分析预设镜像全部基金
    """
    from app import db as database
    from app.ai_analyze.service import analyze_fund

    codes: list[str] = []
    if getattr(args, "codes", None):
        codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    elif getattr(args, "preset", None):
        from app.preset_access import owned_preset, snapshot_items
        if not owned_preset(args.preset, args.user):
            raise ValueError('预设不存在或不属于此用户')
        codes = [row['code'] for row in (snapshot_items(args.preset, args.user) or [])]
    else:
        print("错误：需指定 --codes 或 --preset", file=sys.stderr)
        sys.exit(1)

    if not codes:
        print("无基金需要分析", file=sys.stderr)
        sys.exit(1)

    print(f"开始分析 {len(codes)} 只基金...", flush=True)
    results = []
    for i, code in enumerate(codes, 1):
        fund = database.select_one("fund_details", [("fund_code", f"eq.{code}")])
        name = fund["fund_name"] if fund else code
        print(f"[{i}/{len(codes)}] {code} {name} ...", end=" ", flush=True)
        t0 = time.time()
        try:
            ai = analyze_fund(code)
            elapsed = time.time() - t0
            print(f"★{ai.get('rating')} 实力{ai.get('skill_score')} {ai.get('luck_verdict')} ({elapsed:.0f}s)")
            results.append({"code": code, "status": "ok", "rating": ai.get("rating")})
        except Exception as e:
            print(f"失败: {e}")
            results.append({"code": code, "status": "error", "error": str(e)})

    ok = sum(1 for r in results if r["status"] == "ok")
    print(f"\n完成: {ok}/{len(codes)} 成功")
    if args.json:
        from . import output
        output.emit(results, True, None)
    if ok != len(codes):
        raise SystemExit(1)
