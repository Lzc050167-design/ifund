"""Current dealing status for perpetual selection. Never backfill history with live quotes."""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
import logging
from pathlib import Path
import re
import tempfile
import threading
import time

import requests

from app.config import runtime_path

_URL = "https://fund.eastmoney.com/Data/Fund_JJJZ_Data.aspx"
_LOCK = threading.Lock()
_REFRESH = 1800
_MAX_AGE = 21600
_HINT = re.compile(r"持有期|定期开放|定开|封闭|滚动持有|定期可赎回|[年月天周]持有")


def parse(text: str) -> dict:
    """Decode only the JSON array in the provider's JS wrapper. Reject incomplete pages."""
    _, sep, payload = text.partition("datas:")
    if not sep:
        raise ValueError("缺少申赎数据")
    rows, end = json.JSONDecoder().raw_decode(payload.lstrip())
    trailer = payload.lstrip()[end:]
    if (not isinstance(rows, list) or not rows or f'record:"{len(rows)}"' not in trailer
            or 'pages:"1"' not in trailer):
        raise ValueError("申赎数据不完整")
    result = {}
    for row in rows:
        if (not isinstance(row, list) or len(row) < 10 or not isinstance(row[0], str)
                or not re.fullmatch(r"[0-9]{6}", row[0]) or row[0] in result):
            raise ValueError("申赎数据格式异常")
        result[row[0]] = [str(row[i] or "").strip() for i in (1, 5, 6, 7, 9)]
    return result


def download() -> dict:
    """One batch query, independent of the user's fund list."""
    response = requests.get(_URL, params={"t": 8, "page": "1,50000", "js": "reData", "sort": "fcode,asc"},
                            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://fund.eastmoney.com/"},
                            timeout=(4, 15))
    response.raise_for_status()
    return parse(response.content.decode("utf-8-sig"))


def snapshot() -> tuple[dict, bool]:
    """Refresh at most every 30 minutes. Only fall back to a recent, timestamped copy."""
    path = runtime_path() / "perpetual_dealing.json"
    with _LOCK:
        now = int(time.time())
        cached = {}
        try:
            data = json.loads(path.read_text(encoding="utf8"))
            age = now - data["checked"]
            if (0 <= age <= _MAX_AGE and isinstance(data["rows"], dict) and data["rows"]
                    and all(isinstance(v, list) and len(v) == 5 and all(isinstance(x, str) for x in v)
                            for v in data["rows"].values())):
                cached = data
                if age < _REFRESH:
                    return cached, False
        except (OSError, KeyError, TypeError, ValueError):
            pass
        try:
            fresh = {"checked": now, "rows": download()}
        except (requests.RequestException, ValueError) as exc:
            logging.warning("申赎状态更新失败 %s", type(exc).__name__)
            return cached, True
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf8") as tmp:
                json.dump(fresh, tmp, ensure_ascii=False)
            Path(tmp.name).replace(path)
        except OSError:
            logging.warning("申赎状态缓存写入失败")
        return fresh, False


def verified_terms() -> dict:
    """Optional contract restrictions maintained by code outside the public feed."""
    path = runtime_path() / "perpetual_terms.json"
    if not path.exists():
        return {}
    rules = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(rules, dict):
        raise ValueError("请检查 perpetual_terms.json 的格式")
    for code, rule in rules.items():
        if (not re.fullmatch(r"[0-9]{6}", code) or not isinstance(rule, dict)
                or rule.keys() - {"minimum_days", "periodic", "closed_until", "source"}):
            raise ValueError("请检查 perpetual_terms.json 的基金代码及字段")
        if (not isinstance(rule.get("minimum_days", 0), int) or rule.get("minimum_days", 0) < 0
                or not isinstance(rule.get("periodic", False), bool)
                or not isinstance(rule.get("closed_until", ""), str)):
            raise ValueError("请检查 perpetual_terms.json 的期限信息")
        if rule.get("closed_until"):
            date.fromisoformat(rule["closed_until"])
    return rules


def _contract_limit(terms: dict) -> str:
    if terms.get("closed_until") and date.fromisoformat(terms["closed_until"]) >= date.today():
        return f"封闭至 {terms['closed_until']}"
    if terms.get("minimum_days", 0) > 0:
        return f"最短持有 {terms['minimum_days']} 天"
    if terms.get("periodic"):
        return "合同约定定期开放"
    return ""


def _decision(row: list[str], terms: dict) -> tuple[str, str]:
    if not row:
        return "待核实", "数据源未返回该代码的申赎状态"
    _, buy, sell, next_day, limit = row
    info = f"{buy or '申购未知'}、{sell or '赎回未知'}"
    if next_day:
        info += f"，下次开放日 {next_day}"
    if buy in {"暂停申购", "场内交易", "封闭期", "认购期"} or sell in {"暂停赎回", "场内交易", "封闭期", "认购期"}:
        return "受限", info
    restriction = _contract_limit(terms)
    if restriction:
        return "受限", restriction
    if buy not in {"开放申购", "限大额"} or sell != "开放赎回":
        return "待核实", info
    if buy == "限大额":
        return "限大额", f"日累计申购上限 {limit} 元" if limit and limit != "100000000000" else "申购限额请查公告"
    return "", ""


def screen(funds: list[dict], as_of: str | None) -> tuple[list[dict], dict]:
    """Screen by code. Product names may add a reminder, never a veto."""
    report = {"mode": "current", "checked_at": None, "fallback": False, "total": len(funds),
              "blocked": 0, "pending": 0, "limited": 0, "items": []}
    if as_of and as_of > date.today().isoformat():
        raise ValueError("决策日不能晚于今天")
    if as_of and as_of < date.today().isoformat():
        return funds, {**report, "mode": "historical"}
    if not funds:
        return [], report
    data, report["fallback"] = snapshot()
    if data:
        report["checked_at"] = datetime.fromtimestamp(data["checked"], timezone.utc).isoformat()
    try:
        terms = verified_terms()
    except (OSError, ValueError) as exc:
        raise ValueError("请检查本地 perpetual_terms.json 合同限制文件") from exc
    admitted = []
    for fund in funds:
        code = fund["code"]
        row = data.get("rows", {}).get(code, [])
        name = (row and row[0]) or fund["name"]
        status, reason = _decision(row, terms.get(code, {}))
        if status == "受限":
            report["blocked"] += 1
        elif status == "待核实":
            report["pending"] += 1
        else:
            admitted.append({**fund, "name": name})
            if status == "限大额":
                report["limited"] += 1
            if _HINT.search(name):
                status = status or "期限提示"
                reason += ("，" if reason else "") + "请查合同确认持有期限和开放安排"
        if status:
            report["items"].append({"code": code, "name": name, "status": status, "reason": reason})
    report["items"].sort(key=lambda item: item["status"] not in {"受限", "待核实"})
    return admitted, report
