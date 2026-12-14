"""AI 定性分析服务：DeepSeek ReAct 模式（Reason + Act 循环，逐维核验后产出 JSON）。

数据流：``build_bundle(code)``（历史穿透数据包）→ 注入用户提示词 + 作为工具 backend →
模型走「思考(reasoning_content) → 调用 inspect_dimension(act) → 返回观察(observation)」循环，
最终输出严格匹配 ``fund_ai_analysis`` 字段的 JSON。分析过程以 SSE 事件流上报给前端浮窗。
"""
from __future__ import annotations

import datetime
import json
import hashlib
import logging
import os
import re
import threading
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from app import db as database
from app.common.network import local_proxy_address
from app.common.validation import fund_code
from .validation import AnalysisResult

_ANALYSIS_SLOT = threading.Lock()
_MAX_RETRIES = 2

logger = logging.getLogger(__name__)

# 默认提示词的「单一真相源」= prompts/*.md（版本控制、可 git diff、全新项目自带）。
# app_settings 里的同名 key 只是运行时可选覆盖；删除覆盖即回落到这两个文件。
_PROMPT_DIR = Path(__file__).resolve().parent / "prompts"

# 文件缺失时的最小兜底：不让打包疏漏拖垮整个后端启动，但会在日志里报出来。
_FALLBACK_SYSTEM = (
    "你是基金定性分析智能体。使用工具 inspect_dimension 逐维核验数据后，只输出一个 "
    "严格匹配字段定义的 JSON 对象，不要任何解释文字，不要用 markdown 代码块包裹。"
)
_FALLBACK_USER = "请对以下基金做历史穿透定性分析并输出 JSON：\n\n__BUNDLE_JSON__"

_DIMENSION_DESC = (
    "profile(基金档案+业绩指标)、attribution(经理归因)、holdings(持仓漂移/单押判定)、"
    "nav(净值区间表现/当前团队以来收益)、caveats(数据局限)"
)


def _load_prompt_file(name: str, fallback: str) -> str:
    """从 prompts/ 读取提示词文件；缺失时回落到最小兜底并告警。"""
    try:
        return (_PROMPT_DIR / name).read_text(encoding="utf-8")
    except OSError:
        logger.error("提示词文件缺失：%s，已回落到最小兜底", _PROMPT_DIR / name)
        return fallback


DEFAULT_SYSTEM_PROMPT = _load_prompt_file("system.md", _FALLBACK_SYSTEM)
DEFAULT_USER_PROMPT_TEMPLATE = _load_prompt_file("user.md", _FALLBACK_USER)


def get_prompt(key: str, default: str) -> str:
    """读提示词：app_settings 覆盖优先，否则用 default（= prompts/*.md 文件默认值）。"""
    row = database.select_one("app_settings", {"key": f"eq.{key}"})
    return row["value"] if row else default


def set_prompt(key: str, value: str) -> None:
    """写入/更新 app_settings 中的提示词覆盖。"""
    exists = database.select_one("app_settings", {"key": f"eq.{key}"})
    if exists:
        database.update("app_settings", {"key": key}, {"value": value})
    else:
        database.insert("app_settings", {"key": key, "value": value})


def reset_prompt(key: str) -> None:
    """删除 app_settings 中的覆盖，使该提示词回落到 prompts/*.md 文件默认值。"""
    database.delete("app_settings", {"key": key})


# ---------- DeepSeek 配置 ----------

def _windows_proxy_fallback(url: str) -> dict | None:
    """NO_PROXY alone hides the Windows system proxy from urllib and requests."""
    if os.name != "nt" or requests.utils.should_bypass_proxies(url, no_proxy=None):
        return None
    if requests.utils.select_proxy(url, requests.utils.get_environ_proxies(url)):
        return None
    if urllib.request.proxy_bypass_registry(urlsplit(url).hostname or ""):
        return None
    return urllib.request.getproxies_registry()


def _deepseek_config() -> dict:
    """读取 DeepSeek 配置；缺少 API Key 时报错。"""
    key = os.getenv("DEEPSEEK_API_KEY")
    if not key:
        raise RuntimeError("未配置 DEEPSEEK_API_KEY（backend/.env）")
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    return {
        "key": key,
        "base_url": base_url,
        "proxies": _windows_proxy_fallback(base_url),
        "model": os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
    }


def _check_analysis_active(cfg: dict) -> None:
    if cfg.get('cancel') and cfg['cancel'].is_set():
        raise RuntimeError('分析已取消')
    if time.monotonic() >= cfg['deadline']:
        raise RuntimeError('分析超过总时限，结果未保存')


class _TemporaryFailure(RuntimeError):
    """A provider failure that can be retried without replaying earlier tool rounds."""

    def __init__(self, detail: str, retry_after: float = 0, *, try_direct: bool = False):
        super().__init__(detail)
        self.retry_after = retry_after
        self.try_direct = try_direct


def _read_chat_stream(response, cfg: dict) -> tuple[dict, dict, str]:
    """Assemble one complete assistant turn, including interleaved tool arguments."""
    message = {"role": "assistant", "content": ""}
    calls = {}
    usage = {}
    finish = None
    for line in response.iter_lines():
        _check_analysis_active(cfg)
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            if finish:
                if calls:
                    if any(not c["id"] or not c["function"]["name"] for c in calls.values()):
                        raise _TemporaryFailure("DeepSeek 返回的工具调用不完整")
                    message["tool_calls"] = [calls[i] for i in sorted(calls)]
                return message, usage, finish
            break
        chunk = json.loads(data)
        if chunk.get("error"):
            raise RuntimeError("DeepSeek 在生成回复时返回错误")
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices", []):
            delta = choice.get("delta") or {}
            for field in ("content", "reasoning_content"):
                if delta.get(field):
                    message[field] = message.get(field, "") + delta[field]
            for part in delta.get("tool_calls") or []:
                call = calls.setdefault(part["index"], {"type": "function", "id": "",
                                                        "function": {"name": "", "arguments": ""}})
                call["id"] += part.get("id") or ""
                for field in ("name", "arguments"):
                    call["function"][field] += (part.get("function") or {}).get(field) or ""
            finish = choice.get("finish_reason") or finish
    raise _TemporaryFailure("DeepSeek 回复中断，未收到完整结果")


def _chat_once(cfg: dict, messages: list, tools: list | None = None,
          max_tokens: int = 5000) -> tuple[dict, dict, str]:
    """流式读取单轮回复，使活跃的长回复不触发空闲读取超时。"""
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "reasoning_effort": "low",
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if tools:
        payload["tools"] = tools
    try:
        with requests.post(
            f"{cfg['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"},
            json=payload, stream=True, proxies=cfg["proxies"],
            timeout=(min(5, max(0.001, cfg["deadline"] - time.monotonic())),
                     max(0.001, cfg["deadline"] - time.monotonic())),
        ) as resp:
            if resp.status_code in (408, 429, 500, 502, 503, 504):
                try:
                    delay = Retry().get_retry_after(resp) or 0
                except (InvalidHeader, OverflowError):
                    delay = 0
                raise _TemporaryFailure(f"DeepSeek 服务繁忙或暂时不可用（HTTP {resp.status_code}）", delay)
            if resp.status_code != 200:
                raise RuntimeError(f"DeepSeek API 返回 {resp.status_code}，请检查服务配置")
            try:
                return _read_chat_stream(resp, cfg)
            except (ValueError, AttributeError, TypeError, KeyError) as exc:
                raise _TemporaryFailure("DeepSeek 返回的数据片段不完整") from exc
    except requests.exceptions.ProxyError as exc:
        routes = cfg['proxies'] or requests.utils.get_environ_proxies(cfg['base_url'])
        proxy = requests.utils.select_proxy(cfg['base_url'], routes)
        if local_proxy_address(proxy):
            raise _TemporaryFailure("本机代理连接失败，请确认代理已启动", try_direct=True) from exc
        raise _TemporaryFailure("无法连接配置的代理，请检查代理服务") from exc
    except requests.exceptions.SSLError as exc:
        if "EOF" in str(exc):
            raise _TemporaryFailure("与 DeepSeek 的安全连接意外中断") from exc
        raise RuntimeError("无法验证 DeepSeek 的安全连接，请检查网络或代理配置") from exc
    except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
        raise _TemporaryFailure("与 DeepSeek 的连接中断或超时") from exc
    except requests.RequestException as exc:
        _check_analysis_active(cfg)
        raise RuntimeError(f"DeepSeek 请求失败：{exc}") from exc


def _chat(cfg: dict, messages: list, tools: list | None):
    """Retry only the current turn, within a budget shared by the whole analysis."""
    while True:
        _check_analysis_active(cfg)
        try:
            return _chat_once(cfg, messages, tools)
        except _TemporaryFailure as exc:
            _check_analysis_active(cfg)
            retries = cfg.get("retries", 0)
            if retries >= _MAX_RETRIES:
                raise RuntimeError(f"{exc}；自动重试后仍未恢复") from exc
            delay = max(2 ** retries, exc.retry_after)
            if delay >= cfg["deadline"] - time.monotonic():
                raise RuntimeError(f"{exc}；剩余时间不足以再次请求") from exc
            direct = exc.try_direct
            cfg["retries"] = retries + 1
            yield {"type": "retry", "attempt": retries + 1, "detail": str(exc)}
        if cfg["cancel"] is None:
            time.sleep(delay)
        else:
            cfg["cancel"].wait(delay)
        cfg["proxies"] = {"http": "", "https": "", "all": ""} if direct else _windows_proxy_fallback(cfg["base_url"])


# ---------- ReAct 工具 ----------

_TOOLS = [{
    "type": "function",
    "function": {
        "name": "inspect_dimension",
        "description": (
            "按维度读取该基金的确定性数据切片，供你逐维核验后再下结论（避免臆造）。"
            f"dimension 取值：{_DIMENSION_DESC}。数据一律来自本工具返回。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dimension": {
                    "type": "string",
                    "enum": ["profile", "attribution", "holdings", "nav", "caveats"],
                    "description": "要核验的维度",
                }
            },
            "required": ["dimension"],
        },
    },
}]


def _execute_tool(name: str, args: dict, bundle: dict) -> dict:
    """执行工具：返回指定维度的数据切片。"""
    if name != "inspect_dimension":
        return {"detail": f"未知工具 {name}"}
    dim = args.get("dimension")
    slices = {
        "profile": {"meta": bundle.get("meta"), "metrics": bundle.get("metrics")},
        "attribution": {"manager": bundle.get("manager")},
        "holdings": {"holdings": bundle.get("holdings")},
        "nav": {"nav_regime": bundle.get("nav_regime")},
        "caveats": {"data_caveats": bundle.get("data_caveats")},
    }
    if not isinstance(dim, str) or dim not in slices:
        return {"detail": f"未知维度 {dim}，请检查 dimension 参数"}
    return slices[dim]


def _tool_observation(function: dict, bundle: dict) -> tuple[dict, dict]:
    try:
        args = json.loads(function["arguments"])
    except (ValueError, TypeError):
        args = None
    if not isinstance(args, dict):
        return {}, {"detail": "工具参数必须是完整的 JSON 对象，请重新调用"}
    return args, _execute_tool(function["name"], args, bundle)


def _summarize_tool_result(result: dict) -> str:
    """把工具返回的数据切片压缩成一行，供浮窗展示。"""
    summary = json.dumps(result, ensure_ascii=False)[:200]
    if not isinstance(result, dict):
        return summary
    if "manager" in result:
        mgr = result["manager"] or {}
        summary = ("经理归因数据不可用" if not mgr.get("available")
                   else f"经理 {mgr.get('current') or '?'}；团队 {mgr.get('exact_team_years')} 年；"
                        f"覆盖 {mgr.get('exact_team_covers')}；任职段数 {mgr.get('segment_count')}")
    elif "holdings" in result:
        hold = result["holdings"] or {}
        quarters = hold.get("quarters") or []
        latest = quarters[-1] if quarters else {}
        summary = ("持仓数据不可用" if not hold.get("available")
                   else f"{latest.get('quarter', '?')} top10_ratio {hold.get('latest_top10_ratio')}；"
                        f"集中趋势 {hold.get('concentration_trend_top10')}；"
                        f"赛道线索 {hold.get('sector_focus')}")
    elif "nav_regime" in result:
        nav = result["nav_regime"] or {}
        summary = ("净值数据不可用" if not nav.get("available")
                   else f"近1y {nav.get('return_last_1y')}；近3y {nav.get('return_last_3y')}；"
                        f"现任以来 {nav.get('return_since_current_team')}")
    elif "meta" in result or "metrics" in result:
        meta = result.get("meta") or {}
        metrics = result.get("metrics") or {}
        summary = (f"{meta.get('name')}｜{meta.get('type')}｜规模 {meta.get('scale_yi')} 亿；"
                   f"3y收益 {metrics.get('return', {}).get('3y')}；"
                   f"3y夏普 {metrics.get('sharpe', {}).get('3y')}")
    elif "data_caveats" in result:
        summary = f"数据局限：{result.get('data_caveats')}"
    return summary


def _extract_json(text: str) -> dict:
    """从模型文本里稳健提取 JSON 对象。"""
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*\n?([\s\S]*?)\n?```", text)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{[\s\S]*\}", text)
    if not match:
        raise ValueError("模型输出中未找到 JSON 对象")
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise ValueError(f"模型输出 JSON 无法解析: {exc}") from exc


def _react_loop(cfg: dict, bundle: dict, system_prompt: str, user_prompt: str,
                max_rounds: int = 6) -> Iterator[dict]:
    """ReAct 主循环（同步 HTTP 阻塞，供单请求专用事件循环调度）。"""
    user_content = user_prompt.replace(
        "__BUNDLE_JSON__", json.dumps(bundle, ensure_ascii=False))
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    rounds = 0
    tool_calls_seen = 0
    for round_index in range(max_rounds):
        _check_analysis_active(cfg)
        final_round = round_index == max_rounds - 1
        if final_round:
            messages.append({"role": "user", "content": "请基于已取得的数据输出最终 JSON。资料不足之处请标明，勿推测。"})
        message, usage, _finish = yield from _chat(cfg, messages, tools=None if final_round else _TOOLS)
        thought = (message.get("reasoning_content") or "").strip() or (message.get("content") or "").strip()
        tool_calls = message.get("tool_calls")
        if tool_calls:
            rounds += 1
            tool_calls_seen += len(tool_calls)
            messages.append(message)
            obs_lines: list[str] = []
            first_args = {}
            for index, tc in enumerate(tool_calls):
                fname = tc["function"]["name"]
                fargs, result = _tool_observation(tc["function"], bundle)
                if index == 0:
                    first_args = fargs
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(result, ensure_ascii=False),
                })
                obs_lines.append(f"{fname}({json.dumps(fargs, ensure_ascii=False)})"
                                 f" → {_summarize_tool_result(result)}")
            yield {
                "type": "round",
                "round": rounds,
                "thought": thought[:1000],
                "action": tool_calls[0]["function"]["name"],
                "args": first_args,
                "observation": "；".join(obs_lines)[:600],
            }
            continue

        content = message.get("content") or ""
        if content.strip():
            try:
                ai = AnalysisResult.model_validate(_extract_json(content)).model_dump()
            except ValueError as exc:
                messages.append(message)
                messages.append({
                    "role": "user",
                    "content": f"你上次的输出未包含有效 JSON（{exc}）。请只输出一个 JSON 对象，不要解释。",
                })
                continue
            yield {"type": "chunk", "text": content}
            yield {
                "type": "done", "ai": ai, "rounds": rounds,
                "tool_calls": tool_calls_seen, "model": cfg["model"], "usage": usage,
            }
            return
        messages.append(message)
        messages.append({"role": "user", "content": "请输出最终 JSON 对象。"})

    raise RuntimeError(f"超过最大轮数（{max_rounds}）仍未获得最终结果")


# ---------- 落库 ----------

def _txt(value):
    return str(value).strip() if value not in (None, "") and str(value).strip() else None


def _int(value):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _flt(value):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def save_ai_analysis(code: str, ai: dict, *, prompt_version: str | None = None,
                     data_version: str | None = None) -> None:
    """把 AI 分析结果 upsert 进 fund_ai_analysis。"""
    fund_code(code)
    ai = AnalysisResult.model_validate(ai).model_dump()
    fields = {
        "manager": _txt(ai.get("manager")),
        "verdict": _txt(ai.get("verdict")),
        "rating": _int(ai.get("rating")),
        "recommend": _int(ai.get("recommend")),
        "skill_score": _int(ai.get("skill_score")),
        "luck_verdict": ai.get("luck_verdict"),
        "skill_reason": _txt(ai.get("skill_reason")),
        "concentration": ai.get("concentration"),
        "concentration_reason": _txt(ai.get("concentration_reason")),
        "fund_kind": ai.get("fund_kind"),
        "hard_thesis": _txt(ai.get("hard_thesis")),
        "tenure_years": _flt(ai.get("tenure_years")),
        "is_original": _int(ai.get("is_original")),
        "is_comanaged": _int(ai.get("is_comanaged")),
        "scale_risk": ai.get("scale_risk"),
        "style_stability": ai.get("style_stability"),
        "turnover_note": _txt(ai.get("turnover_note")),
        "tags": json.dumps(ai.get("tags") or [], ensure_ascii=False),
        "confidence": ai.get("confidence"),
        "model": ai.get("model") or os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
        "data_basis": _txt(ai.get("data_basis")),
        "analyzed_at": datetime.datetime.now().isoformat(),
        "updated_at": datetime.datetime.now().isoformat(),
    }
    if prompt_version is not None:
        fields.update(prompt_version=prompt_version, data_version=data_version)
    exists = database.select_one("fund_ai_analysis", {"fund_code": f"eq.{code}"})
    if exists:
        database.update("fund_ai_analysis", {"fund_code": code}, fields)
    else:
        database.insert("fund_ai_analysis", {"fund_code": code, **fields})


def analyze_fund_streaming(code: str, cancel=None) -> Iterator[dict]:
    """One bounded synchronous analysis job; generator closure releases its slot."""
    fund_code(code)
    # Nonblocking admission spans generator yields; finally releases the lock on closure.
    if not _ANALYSIS_SLOT.acquire(blocking=False):  # pylint: disable=consider-using-with
        yield {'type': 'error', 'detail': '已有 AI 分析运行中', 'status': 409}
        return
    try:
        cfg = _deepseek_config()
        cfg.update(deadline=time.monotonic() + min(300, max(10, float(os.getenv('AI_TIMEOUT_SECONDS', '150')))),
                   cancel=cancel)
        yield {'type': 'started'}
        from cli.bundle import build_bundle  # pylint: disable=import-outside-toplevel
        bundle = build_bundle(code)
        if not bundle:
            raise ValueError('基金数据不足，无法分析')
        system_prompt = get_prompt('ai_analyze_system', DEFAULT_SYSTEM_PROMPT)
        user_prompt = get_prompt('ai_analyze_user', DEFAULT_USER_PROMPT_TEMPLATE)
        for item in _react_loop(cfg, bundle, system_prompt, user_prompt):
            _check_analysis_active(cfg)
            if item.get('type') == 'done':
                item['ai']['model'] = cfg['model']
                prompt_hash = hashlib.sha256((system_prompt + '\n' + user_prompt).encode()).hexdigest()
                data_hash = hashlib.sha256(json.dumps(bundle, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                save_ai_analysis(code, item['ai'], prompt_version=prompt_hash, data_version=data_hash)
            yield item
    except (ValueError, RuntimeError, requests.RequestException) as exc:
        logger.exception('AI analysis failed for %s', code)
        yield {'type': 'error', 'detail': str(exc)}
    finally:
        _ANALYSIS_SLOT.release()


def analyze_fund(code: str) -> dict:
    """CLI uses exactly the same validator and persistence path as HTTP."""
    error = '分析未完成'
    for result in analyze_fund_streaming(code):
        if result.get('type') == 'done':
            return result['ai']
        if result.get('type') == 'error':
            error = result['detail']
    raise RuntimeError(error)
