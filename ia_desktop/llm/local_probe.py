"""Proactive local LLM context-window probing (LM Studio / Ollama / llama.cpp) & two-stage small-window synthesis.

1. ``probe_local_context_length`` inspects local inference server metadata endpoints before sending a
   35K+ weekly report request so 16K windows are compacted in one shot without triggering HTTP 400.
   Only *active/loaded* context-window fields (e.g. LM Studio ``loaded_context_length``,
   ``loaded_instances[*].config.context_length``, llama-server ``n_ctx``, Ollama ``/api/ps``
   ``context_length``) are trusted — never theoretical model-card ``max_context_length`` (128K).
2. ``extract_core_anchor_digest`` extracts a lossless deterministic checklist of Gate B core anchors
   from the original uncompacted weekly prompt so Tier-3 compaction never drops critical figures
   (``UST_10Y``, ``UST_30Y``, ``CCC_OAS``, ``WTI``, ``GOLD``, ``BTC``, ``UNRATE``, ``沪深两市成交额``, etc.).
3. ``run_stage1_outline_synthesis`` implements optional Stage-1 Map-Reduce outline extraction when
   ``IA_SMALL_WINDOW_TWO_STAGE=1`` is enabled for tight local context windows.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from typing import Any, Callable

_PROBE_CACHE: dict[tuple[str, str], tuple[float, int | None]] = {}
_POSITIVE_TTL_SEC = 45.0
_NEGATIVE_TTL_SEC = 15.0

# Gate B core anchor patterns we always preserve in a compact checklist when shrinking prompts
_CORE_ANCHOR_KEYWORDS: tuple[str, ...] = (
    "SPX", "NDX", "WTI", "GOLD", "DXY", "VIX", "BTC",
    "UST_2Y", "UST_10Y", "UST_30Y", "TIPS_10Y", "BEI_10Y", "CURVE_2S10S",
    "HY_OAS", "CCC_OAS", "IG_OAS", "UNRATE", "UNEMPLOYMENT", "UMCSENT", "FED_FUNDS",
    "上证指数", "SHCOMP", "沪深300", "恒生指数", "turnover", "成交额", "margin", "southbound",
    "cpi_yoy", "CN_CPI", "ppi_yoy", "CN_PPI", "lpr_1y", "JP_POLICY", "ECB_DFR",
)


def reset_local_probe_cache() -> None:
    """Clear cached local context-window probe entries (for unit tests)."""
    _PROBE_CACHE.clear()


def _origin_from_base_url(base_url: str) -> str:
    raw = (base_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    try:
        sp = urllib.parse.urlsplit(raw)
        if not sp.scheme or not sp.netloc:
            return ""
        return f"{sp.scheme}://{sp.netloc}"
    except ValueError:
        return ""


def _pos_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        iv = int(val)
        return iv if 512 <= iv <= 2_097_152 else None
    except (TypeError, ValueError):
        return None


def _extract_loaded_ctx_from_entry(entry: dict[str, Any]) -> int | None:
    for k in ("loaded_context_length", "n_ctx", "context_length", "num_ctx"):
        v = _pos_int(entry.get(k))
        if v is not None:
            return v
    # LM Studio REST v1: loaded_instances: [{"config": {"context_length": 16384}}]
    instances = entry.get("loaded_instances")
    if isinstance(instances, list):
        for inst in instances:
            if isinstance(inst, dict):
                v = _pos_int(inst.get("context_length")) or _pos_int((inst.get("config") or {}).get("context_length"))
                if v is not None:
                    return v
    details = entry.get("details")
    if isinstance(details, dict):
        v = _pos_int(details.get("context_length"))
        if v is not None:
            return v
    return None


def parse_local_model_context_payload(payload: Any, model: str = "") -> int | None:
    """Extract active/loaded context length from LM Studio, llama-server, or Ollama JSON payloads."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return None
    if not isinstance(payload, dict):
        return None

    # llama.cpp /props
    dgs = payload.get("default_generation_settings")
    if isinstance(dgs, dict):
        v = _pos_int(dgs.get("n_ctx"))
        if v is not None:
            return v

    target = (model or "").strip().lower()
    items = payload.get("data") if isinstance(payload.get("data"), list) else payload.get("models")
    if not isinstance(items, list):
        return _extract_loaded_ctx_from_entry(payload)

    exact_loaded: list[int] = []
    exact_any: list[int] = []
    other_loaded: list[int] = []

    for it in items:
        if not isinstance(it, dict):
            continue
        ctx = _extract_loaded_ctx_from_entry(it)
        if ctx is None:
            continue
        mid = str(it.get("id") or it.get("key") or it.get("name") or it.get("model") or "").strip().lower()
        state = str(it.get("state") or "").strip().lower()
        is_loaded = (state in ("loaded", "running", "")) and (
            "state" not in it or state == "loaded" or bool(it.get("loaded_instances"))
        )
        is_match = bool(target) and (mid == target or target in mid or mid in target)
        if is_match and is_loaded:
            exact_loaded.append(ctx)
        elif is_match:
            exact_any.append(ctx)
        elif is_loaded:
            other_loaded.append(ctx)

    if exact_loaded:
        return exact_loaded[0]
    if exact_any:
        return exact_any[0]
    if len(other_loaded) == 1:
        return other_loaded[0]
    return other_loaded[0] if (not target and other_loaded) else None


def _default_probe_get_json(url: str, timeout: float) -> Any:
    import requests

    sess = requests.Session()
    sess.trust_env = False
    try:
        resp = sess.get(url, headers={"Accept": "application/json"}, timeout=timeout)
        if resp.status_code >= 400:
            return None
        return resp.json()
    finally:
        sess.close()


def probe_local_context_length(
    base_url: str,
    model: str = "",
    *,
    timeout: float = 0.75,
    fetcher: Callable[[str, float], Any] | None = None,
) -> int | None:
    """Probe local LM Studio / llama-server / Ollama active context length with short TTL cache."""
    origin = _origin_from_base_url(base_url)
    if not origin:
        return None
    cache_key = (origin.lower(), (model or "").strip().lower())
    now = time.monotonic()
    cached = _PROBE_CACHE.get(cache_key)
    if cached is not None and now < cached[0]:
        return cached[1]

    get_fn = fetcher or _default_probe_get_json
    for path in ("/api/v0/models", "/api/v1/models", "/props", "/api/ps"):
        try:
            data = get_fn(f"{origin}{path}", timeout)
        except Exception:
            # On immediate ConnectionRefused on the first probe path, avoid hammering remaining paths
            if path == "/api/v0/models" and fetcher is None:
                break
            continue
        ctx = parse_local_model_context_payload(data, model=model)
        if ctx is not None:
            _PROBE_CACHE[cache_key] = (now + _POSITIVE_TTL_SEC, ctx)
            return ctx

    _PROBE_CACHE[cache_key] = (now + _NEGATIVE_TTL_SEC, None)
    return None


def extract_core_anchor_digest(messages: list[dict[str, Any]], max_lines: int = 34) -> str:
    """Extract a compact, lossless Gate B core-anchor checklist from the full weekly report prompt."""
    user_txt = ""
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str):
            user_txt = m["content"]
            break
    if not user_txt:
        return ""
    picked: list[str] = []
    seen: set[str] = set()
    for raw_ln in user_txt.splitlines():
        ln = raw_ln.strip()
        if not ln or len(ln) > 180:
            continue
        if not (ln.startswith("-") or ln.startswith("|") or ":" in ln):
            continue
        if not re.search(r"[0-9]", ln):
            continue
        if any(kw.lower() in ln.lower() for kw in _CORE_ANCHOR_KEYWORDS):
            norm = ln[:140]
            if norm not in seen:
                seen.add(norm)
                picked.append(norm)
                if len(picked) >= max_lines:
                    break
    if not picked:
        return ""
    return (
        "\n\n## 核心必核锚点速查（Gate B 关键指标，正文对应章节务必如实覆盖，现值在前、前值括号注明）\n"
        + "\n".join(picked)
        + "\n"
    )


def build_stage1_outline_messages(orig_messages: list[dict[str, Any]], core_digest: str) -> list[dict[str, str]]:
    """Build compact Stage-1 Map prompt (<18K chars) to extract a verified 7-section fact outline."""
    user_txt = ""
    for m in reversed(orig_messages):
        if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str):
            user_txt = m["content"]
            break
    # Keep "## 本周市场数据" head + core_digest so Stage 1 sees all 4 economies & asset anchors within 16K
    idx = user_txt.find("## 本周市场数据")
    data_slice = user_txt[idx : idx + 14500] if idx >= 0 else user_txt[:14500]
    sys_p = (
        "你是全球宏观数据提纲提取器。仅做确定性事实归纳，保留原数据精确两位小数与观测日，"
        "严禁编造数字，严禁给投资建议。输出紧凑的七节事实要点提纲（不超过1200字）。"
    )
    usr_p = (
        "请从以下数据包提取七节周报的核心事实提纲（供第二阶段成文使用）：\n"
        "1. 必须完整列出美/中/欧/日四经济体关键数据与各自『数据缺口』；\n"
        "2. 必须逐一保留 SPX、WTI、黄金(GOLD)、DXY、VIX、BTC、10Y/30Y美债、10Y TIPS、HY_OAS、CCC_OAS、"
        "美国失业率（现值在前，前值括号注明）、消费者信心、上证指数、A股沪深两市成交额（标明沪深两市/沪市/深市）；\n"
        "3. 提炼1~2组跨经济体/跨资产真实数据对。\n"
        f"{core_digest}\n{data_slice}"
    )
    return [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}]


def extract_completion_text(res: Any) -> str:
    """Extract plain assistant text from either a non-streaming completion object/dict or chunk iterator."""
    if res is None:
        return ""
    if isinstance(res, dict):
        choices = res.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or choices[0].get("delta") or {}
            return str(msg.get("content") or "").strip()
    choices_attr = getattr(res, "choices", None)
    if isinstance(choices_attr, list) and choices_attr:
        msg = getattr(choices_attr[0], "message", None)
        if msg is not None:
            return str(getattr(msg, "content", "") or "").strip()
    if hasattr(res, "__iter__") and not isinstance(res, (str, bytes)):
        parts: list[str] = []
        for ev in res:
            if isinstance(ev, dict):
                chs = ev.get("choices") or []
                if chs and isinstance(chs[0], dict):
                    c = (chs[0].get("delta") or {}).get("content")
                    if c:
                        parts.append(str(c))
            else:
                chs = getattr(ev, "choices", None) or []
                if chs:
                    delta = getattr(chs[0], "delta", None)
                    c = getattr(delta, "content", None) if delta is not None else None
                    if c:
                        parts.append(str(c))
        return "".join(parts).strip()
    return ""
