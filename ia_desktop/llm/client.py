"""OpenAI-compatible and Anthropic LLM client (completion, SSE streaming, model listing, connection test)."""
from __future__ import annotations

import json
import re
from typing import Any, Iterator

import requests

from ia_desktop.llm.context_guard import (
    CompactionResult,
    ContextOverflowInfo,
    MIN_GENERIC_CONTEXT_TOKENS,
    MIN_REPORT_CONTEXT_TOKENS,
    UnrecoverableContextError,
    compact_messages_to_budget,
    compute_prompt_budget,
    count_messages_chars,
    detect_unsupported_params,
    extract_error_text_and_status,
    format_unrecoverable_message,
    is_weekly_report_prompt,
    next_reasoning_effort_fallback,
    parse_context_overflow,
    parse_max_output_limit,
    to_openai_wire_reasoning_effort,
)
from ia_desktop.llm.presets import ensure_resolved
from ia_desktop.net.http_client import http_request, http_stream, raise_for_status_with_detail
from ia_desktop.net.proxy import requests_session_candidates

# Hookable transport bindings (forwardable from llm_providers facade for unit tests)
_http_request = http_request
_http_stream = http_stream

_MAX_CONTEXT_RETRIES: int = 3


def _adapt_on_overflow(
    messages: list[dict[str, Any]],
    cur_max_tokens: int,
    overflow: ContextOverflowInfo,
    compact_attempt: int,
    dropped_all: list[str],
) -> tuple[list[dict[str, Any]], int, str | None, str]:
    """Compute compacted ``messages`` and clamped ``max_tokens`` or raise ``UnrecoverableContextError``."""
    report_mode = is_weekly_report_prompt(messages)
    min_ctx = MIN_REPORT_CONTEXT_TOKENS if report_mode else MIN_GENERIC_CONTEXT_TOKENS
    before_chars = count_messages_chars(messages)
    if (overflow.context_limit is not None and overflow.context_limit < min_ctx) or compact_attempt >= _MAX_CONTEXT_RETRIES:
        raise UnrecoverableContextError(
            format_unrecoverable_message(overflow, last_chars=before_chars, dropped_labels=dropped_all, report_mode=report_mode),
            info=overflow,
        )
    tighten = 0.90 ** compact_attempt
    target_chars, clamped_max, _target_tok = compute_prompt_budget(
        before_chars, overflow, cur_max_tokens, tighten_factor=tighten
    )
    new_max = cur_max_tokens
    max_changed = False
    if clamped_max is not None and clamped_max < cur_max_tokens:
        new_max = clamped_max
        max_changed = True
    comp = compact_messages_to_budget(messages, target_chars) if target_chars < before_chars else CompactionResult(
        messages=messages, changed=False, tier=0, before_chars=before_chars, after_chars=before_chars
    )
    if not comp.changed and not max_changed:
        raise UnrecoverableContextError(
            format_unrecoverable_message(overflow, last_chars=before_chars, dropped_labels=dropped_all, report_mode=report_mode),
            info=overflow,
        )
    note: str | None = None
    ctx_lbl = f"{overflow.context_limit}" if overflow.context_limit else "受限"
    if comp.changed:
        for lbl in comp.dropped_labels:
            if lbl not in dropped_all:
                dropped_all.append(lbl)
        note = (
            f"> ⚠️ [上下文自适应] 检测到模型上下文上限 {ctx_lbl} tokens，"
            f"已自动精简输入 ({before_chars}→{comp.after_chars} 字符) 后继续生成。\n\n"
        )
    return comp.messages, new_max, note, f"ctx={ctx_lbl}"


def _session_candidates(url: str) -> list[tuple[bool, dict[str, str] | None]]:
    """Compatibility helper returning ``[(trust_env, proxies)]`` from the unified proxy layer."""
    return [(trust_env, proxies) for _label, trust_env, proxies in requests_session_candidates(url)]


def _sanitize_api_key(raw: Any) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", "", str(raw or "")).strip() or "local"


def _build_anthropic_payload(
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    *,
    stream: bool = False,
) -> dict[str, Any]:
    system_parts = [m["content"] for m in messages if m.get("role") == "system"]
    user_messages = [
        {"role": m.get("role", "user"), "content": m.get("content", "")}
        for m in messages
        if m.get("role") != "system"
    ]
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": user_messages,
    }
    if system_parts:
        payload["system"] = "\n".join(system_parts)
    if stream:
        payload["stream"] = True
    return payload


def chat_completion(
    messages: list[dict[str, str]],
    config: dict[str, Any] | None = None,
    temperature: float = 0.2,
    max_tokens: int = 1024,
    timeout: int = 60,
) -> dict[str, Any]:
    """Execute a non-streaming chat completion request (OpenAI-compatible or Anthropic)."""
    cfg = ensure_resolved(config)
    if not cfg.get("complete"):
        raise ValueError(f"Incomplete LLM config, missing: {', '.join(cfg.get('missing', []))}")

    base_url = cfg["base_url"].rstrip("/")
    api_key = _sanitize_api_key(cfg["api_key"])
    model = cfg["model"]
    api_style = cfg.get("api_style", "openai")
    cur_messages: list[dict[str, Any]] = [dict(m) for m in messages]
    cur_max = max_tokens
    dropped_all: list[str] = []
    compact_attempt = 0

    if api_style == "anthropic":
        url = base_url if base_url.endswith("/messages") else f"{base_url}/v1/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        while True:
            payload = _build_anthropic_payload(model, cur_messages, temperature, cur_max)
            resp = _http_request("POST", url, headers=headers, json_body=payload, timeout=timeout)
            if resp.status_code in (400, 413, 422):
                body_txt = getattr(resp, "text", "") or ""
                overflow = parse_context_overflow(body_txt, resp.status_code)
                if overflow is not None:
                    cur_messages, cur_max, _note, _ = _adapt_on_overflow(
                        cur_messages, cur_max, overflow, compact_attempt, dropped_all
                    )
                    compact_attempt += 1
                    continue
                out_cap = parse_max_output_limit(body_txt, resp.status_code)
                if out_cap is not None and out_cap < cur_max:
                    cur_max = out_cap
                    continue
            raise_for_status_with_detail(resp)
            data = resp.json()
            text = "".join(
                block.get("text", "")
                for block in data.get("content", [])
                if isinstance(block, dict) and block.get("type") == "text"
            )
            return {"content": text, "model": data.get("model", model), "raw": data}

    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    cur_effort = to_openai_wire_reasoning_effort(str(cfg.get("reasoning_effort") or "").strip())
    tried_efforts: set[str] = set()
    while True:
        payload: dict[str, Any] = {
            "model": model,
            "messages": cur_messages,
            "temperature": temperature,
            "max_tokens": cur_max,
        }
        if cur_effort:
            payload["reasoning_effort"] = cur_effort
        resp = _http_request("POST", url, headers=headers, json_body=payload, timeout=timeout)
        if resp.status_code in (400, 413, 422):
            body_txt = getattr(resp, "text", "") or ""
            overflow = parse_context_overflow(body_txt, resp.status_code)
            if overflow is not None:
                cur_messages, cur_max, _note, _ = _adapt_on_overflow(
                    cur_messages, cur_max, overflow, compact_attempt, dropped_all
                )
                compact_attempt += 1
                continue
            out_cap = parse_max_output_limit(body_txt, resp.status_code)
            if out_cap is not None and out_cap < cur_max:
                cur_max = out_cap
                continue
            if cur_effort and "reasoning_effort" in detect_unsupported_params(body_txt, resp.status_code):
                tried_efforts.add(cur_effort.lower())
                cur_effort = next_reasoning_effort_fallback(cur_effort, body_txt, tried_efforts) or ""
                if cur_effort:
                    tried_efforts.add(cur_effort.lower())
                continue
            if resp.status_code == 400:
                # 兼容部分本地网关或推理模型 (o1/o3/gpt-5 等) 拒绝 temperature/max_tokens 参数的场景
                minimal_payload = {"model": model, "messages": cur_messages}
                resp2 = _http_request("POST", url, headers=headers, json_body=minimal_payload, timeout=timeout)
                if resp2.status_code < 400:
                    resp = resp2
        break
    raise_for_status_with_detail(resp)
    data = resp.json()
    return {"content": _chat_completion_content(data), "model": data.get("model", model), "raw": data}


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)


def _strip_think_tags(text: str) -> str:
    """Strip inline ``<think>...</think>`` reasoning blocks when answer text follows."""
    s = str(text or "")
    if "<think>" not in s:
        return s
    cleaned = _THINK_BLOCK_RE.sub("", s).strip()
    if cleaned:
        return cleaned
    if "</think>" not in s and s.lstrip().startswith("<think>"):
        return ""
    return s


def _extract_choice_content(msg_obj: dict[str, Any]) -> str:
    raw = str(msg_obj.get("content") or "")
    cleaned = _strip_think_tags(raw) if raw else ""
    if cleaned:
        return cleaned
    return str(msg_obj.get("reasoning_content") or msg_obj.get("reasoning") or raw or "")


def _chat_completion_content(data: dict[str, Any]) -> str:
    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg_obj = choices[0].get("message") or {}
        return _extract_choice_content(msg_obj)
    return ""


def list_remote_models(config: dict[str, Any] | None = None, timeout: int = 15) -> list[str]:
    """Query ``GET /models`` on an OpenAI-compatible endpoint (or return configured Anthropic model)."""
    cfg = ensure_resolved(config)
    base_url = (cfg.get("base_url") or "").rstrip("/")
    if not base_url:
        return []
    if cfg.get("api_style") == "anthropic":
        return [cfg.get("model") or "claude-3-5-sonnet-latest"]
    url = base_url[:-len("/chat/completions")] + "/models" if base_url.endswith("/chat/completions") else f"{base_url}/models"
    api_key = _sanitize_api_key(cfg.get("api_key"))
    headers = {"Authorization": f"Bearer {api_key}"}
    resp = _http_request("GET", url, headers=headers, timeout=timeout)
    raise_for_status_with_detail(resp)
    data = resp.json()
    return [m["id"] for m in data.get("data", []) if isinstance(m, dict) and "id" in m]


def test_connection(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Test LLM connectivity and enrich failure diagnostics with ``/models`` probe hints."""
    cfg = ensure_resolved(config)
    if not cfg.get("complete"):
        return {
            "ok": False,
            "provider": cfg.get("provider"),
            "error": f"Missing required fields: {', '.join(cfg.get('missing', []))}",
        }
    test_cfg = (
        {**cfg, "reasoning_effort": "none"}
        if (cfg.get("is_local") and not cfg.get("reasoning_effort") and cfg.get("api_style", "openai") != "anthropic")
        else cfg
    )
    try:
        res = chat_completion(
            [{"role": "user", "content": "Reply with OK."}],
            config=test_cfg,
            temperature=0.0,
            max_tokens=16,
            timeout=20,
        )
        reply_s = res.get("content", "").strip() or "OK"
        out_doc: dict[str, Any] = {
            "ok": True,
            "provider": cfg.get("provider"),
            "model": res.get("model"),
            "reply": reply_s,
        }
        if cfg.get("is_local"):
            try:
                from ia_desktop.llm.local_probe import probe_local_context_length

                ctx_len = probe_local_context_length(str(cfg.get("base_url") or ""), str(cfg.get("model") or ""))
                if ctx_len is not None:
                    out_doc["loaded_context_length"] = ctx_len
                    tip = "，建议调至 32768+" if ctx_len < 32768 else "，可零裁剪容纳完整周报"
                    out_doc["reply"] = f"{reply_s}  [已探测加载上下文窗口: {ctx_len} tokens{tip}]"
            except Exception:
                pass
        return out_doc
    except Exception as exc:
        err_msg = str(exc)
        if cfg.get("is_local") or "400" in err_msg or "404" in err_msg:
            try:
                models = list_remote_models(cfg, timeout=5)
                if models:
                    sample = ", ".join(models[:6])
                    err_msg += f"（服务端 /models 可达，可用模型: {sample}，请核对模型名称）"
            except Exception:
                pass
        if cfg.get("is_local") and "invalid http request" in err_msg.lower():
            err_msg += "（已绕过系统代理直连本机，若仍报 400 Invalid HTTP Request，请确认该端口运行的是 OpenAI 兼容 HTTP 服务而非代理/WebSocket/HTTPS 端口）"
        return {"ok": False, "provider": cfg.get("provider"), "error": err_msg}


_MOJIBAKE_HINT_RE = re.compile(r"[\u00c2-\u00ef][\u0080-\u00bf]")


def repair_utf8_mojibake(text: str) -> str:
    """Undo UTF-8 bytes mis-decoded as Latin-1/CP1252 (e.g. ``æ ¸å¿ç»è®º`` -> ``核心结论``)."""
    if not text or not _MOJIBAKE_HINT_RE.search(text):
        return text
    for enc in ("latin-1", "cp1252"):
        try:
            fixed = text.encode(enc).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if fixed != text:
            return fixed
    return text


def _force_utf8_encoding(resp: Any) -> None:
    """requests defaults ``text/*`` without charset to ISO-8859-1; SSE/JSON from LLM servers is always UTF-8."""
    try:
        ctype = str((getattr(resp, "headers", None) or {}).get("content-type") or "").lower()
        if "charset=" not in ctype:
            resp.encoding = "utf-8"
    except Exception:
        pass


def _iter_sse_json(resp: requests.Response) -> Iterator[dict[str, Any]]:
    _force_utf8_encoding(resp)
    for raw_line in resp.iter_lines(decode_unicode=True):
        if not raw_line:
            continue
        if isinstance(raw_line, bytes):
            raw_line = raw_line.decode("utf-8", errors="replace")
        line = repair_utf8_mojibake(raw_line.strip())
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            break
        try:
            evt = json.loads(data_str)
        except Exception:
            continue
        if isinstance(evt, dict):
            yield evt


def stream_chat_completion(
    prompt: str,
    system_prompt: str = "You are a helpful macro and investment research assistant.",
    config: dict[str, Any] | None = None,
    on_chunk: Any = None,
    temperature: float = 0.2,
    max_tokens: int = 1024,
    timeout: int = 90,
    prefer_no_thinking: bool = False,
) -> str:
    """Stream SSE chunks via ``on_chunk``; never duplicates already-emitted text on mid-stream disconnect."""
    cfg = ensure_resolved(config)
    if not cfg.get("complete"):
        raise ValueError(f"Incomplete LLM config, missing: {', '.join(cfg.get('missing', []))}")
    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    base_url = cfg["base_url"].rstrip("/")
    api_key = _sanitize_api_key(cfg["api_key"])
    model = cfg["model"]
    api_style = cfg.get("api_style", "openai")

    cur_messages: list[dict[str, Any]] = [dict(m) for m in messages]
    cur_max = max_tokens
    cur_effort = to_openai_wire_reasoning_effort(str(cfg.get("reasoning_effort") or "").strip())
    tried_efforts: set[str] = set()
    dropped_all: list[str] = []
    compact_attempt = 0
    pending_note: str | None = None
    note_emitted = False

    chunks: list[str] = []
    reasoning: list[str] = []

    def _emit_note_once() -> None:
        nonlocal note_emitted
        if pending_note and not note_emitted and on_chunk:
            note_emitted = True
            on_chunk(pending_note)

    def _emit(piece: str) -> None:
        _emit_note_once()
        chunks.append(piece)
        if on_chunk:
            on_chunk(piece)

    in_think = False
    tag_buf = ""

    def _split_partial_tag(text: str, tag: str) -> tuple[str, str]:
        max_k = min(len(text), len(tag) - 1)
        for k in range(max_k, 0, -1):
            if text.endswith(tag[:k]):
                return text[:-k], text[-k:]
        return text, ""

    def _route_content(piece: str) -> None:
        """Divert inline ``<think>...</think>`` blocks (even split across SSE chunks) to ``reasoning``."""
        nonlocal in_think, tag_buf
        rest = tag_buf + piece
        tag_buf = ""
        while rest:
            if in_think:
                end = rest.find("</think>")
                if end < 0:
                    head, tail = _split_partial_tag(rest, "</think>")
                    if head:
                        reasoning.append(head)
                    tag_buf = tail
                    return
                reasoning.append(rest[:end])
                rest = rest[end + len("</think>"):]
                in_think = False
                if not chunks:
                    rest = rest.lstrip()
                continue
            start = rest.find("<think>")
            if start < 0:
                head, tail = _split_partial_tag(rest, "<think>")
                if head and (chunks or head.strip()):
                    _emit(head)
                tag_buf = tail
                return
            before = rest[:start]
            if chunks or before.strip():
                _emit(before)
            rest = rest[start + len("<think>"):]
            in_think = True

    def _flush_tag_buf() -> None:
        nonlocal tag_buf
        if not tag_buf:
            return
        leftover = tag_buf
        tag_buf = ""
        if in_think:
            reasoning.append(leftover)
        elif chunks or leftover.strip():
            _emit(leftover)

    is_local = bool(cfg.get("is_local"))
    disable_thinking_kwargs = False
    if prefer_no_thinking and is_local and not cur_effort and api_style != "anthropic":
        cur_effort = "none"
        disable_thinking_kwargs = True
    thinking_retry_done = False
    finish_reason = ""

    stream_err: Exception | None = None
    while True:
        stream_err = None
        if not chunks:
            reasoning.clear()
            in_think = False
            tag_buf = ""
            finish_reason = ""
        try:
            if api_style == "anthropic":
                url = base_url if base_url.endswith("/messages") else f"{base_url}/v1/messages"
                payload = _build_anthropic_payload(model, cur_messages, temperature, cur_max, stream=True)
                with _http_stream(
                    "POST",
                    url,
                    headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                    json_body=payload,
                    timeout=timeout,
                ) as resp:
                    raise_for_status_with_detail(resp)
                    for evt in _iter_sse_json(resp):
                        if evt.get("type") == "error" or evt.get("error"):
                            err_obj = evt.get("error")
                            err_msg = err_obj.get("message") if isinstance(err_obj, dict) and err_obj.get("message") else str(err_obj or evt)
                            raise RuntimeError(err_msg)
                        if evt.get("type") == "content_block_delta":
                            delta_obj = evt.get("delta") or {}
                            if delta_obj.get("text"):
                                _emit(delta_obj["text"])
                            elif delta_obj.get("thinking"):
                                reasoning.append(delta_obj["thinking"])
            else:
                url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
                stream_payload: dict[str, Any] = {
                    "model": model,
                    "messages": cur_messages,
                    "temperature": temperature,
                    "max_tokens": cur_max,
                    "stream": True,
                }
                if cur_effort:
                    stream_payload["reasoning_effort"] = cur_effort
                if disable_thinking_kwargs:
                    stream_payload["chat_template_kwargs"] = {"enable_thinking": False}
                with _http_stream(
                    "POST",
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json_body=stream_payload,
                    timeout=timeout,
                ) as resp:
                    raise_for_status_with_detail(resp)
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "application/json" in ctype and "event-stream" not in ctype:
                        data = resp.json()
                        if isinstance(data, dict) and data.get("error"):
                            err_obj = data.get("error")
                            err_msg = err_obj.get("message") if isinstance(err_obj, dict) and err_obj.get("message") else str(err_obj)
                            raise RuntimeError(err_msg)
                        content = _chat_completion_content(data)
                        if content:
                            _emit(content)
                            return content
                    else:
                        for evt in _iter_sse_json(resp):
                            if evt.get("error"):
                                err_obj = evt.get("error")
                                err_msg = err_obj.get("message") if isinstance(err_obj, dict) and err_obj.get("message") else str(err_obj)
                                raise RuntimeError(err_msg)
                            choices = evt.get("choices") or []
                            if choices and isinstance(choices[0], dict):
                                delta_obj = choices[0].get("delta") or {}
                                if delta_obj.get("content"):
                                    _route_content(str(delta_obj["content"]))
                                elif delta_obj.get("reasoning_content") or delta_obj.get("reasoning"):
                                    reasoning.append(str(delta_obj.get("reasoning_content") or delta_obj.get("reasoning")))
                                if choices[0].get("finish_reason"):
                                    finish_reason = str(choices[0]["finish_reason"]).lower()
                        _flush_tag_buf()
                if (
                    not chunks
                    and reasoning
                    and finish_reason == "length"
                    and not thinking_retry_done
                ):
                    # Thinking chain exhausted the output budget before any answer text: retry once with thinking off
                    thinking_retry_done = True
                    cur_effort = "none"
                    disable_thinking_kwargs = True
                    pending_note = (
                        f"> ℹ️ 模型思考过程耗尽输出预算（{cur_max} tokens）尚未输出正文，"
                        "已自动关闭思考模式重新生成…\n\n"
                    )
                    continue
            break
        except UnrecoverableContextError:
            raise
        except Exception as exc:
            _flush_tag_buf()
            if not chunks:
                status, err_text = extract_error_text_and_status(exc)
                overflow = parse_context_overflow(err_text, status, allow_ok_status=True)
                if overflow is not None:
                    cur_messages, cur_max, note, _ = _adapt_on_overflow(
                        cur_messages, cur_max, overflow, compact_attempt, dropped_all
                    )
                    if note:
                        pending_note = note
                    compact_attempt += 1
                    continue
                out_cap = parse_max_output_limit(err_text, status, allow_ok_status=True)
                if out_cap is not None and out_cap < cur_max:
                    cur_max = out_cap
                    continue
                bad_params = detect_unsupported_params(err_text, status, allow_ok_status=True)
                if disable_thinking_kwargs and "chat_template_kwargs" in bad_params:
                    disable_thinking_kwargs = False
                    continue
                if cur_effort and "reasoning_effort" in bad_params:
                    tried_efforts.add(cur_effort.lower())
                    cur_effort = next_reasoning_effort_fallback(cur_effort, err_text, tried_efforts) or ""
                    if cur_effort:
                        tried_efforts.add(cur_effort.lower())
                    continue
            stream_err = exc
            break

    if chunks:
        if stream_err is not None:
            _emit(f"\n\n[流式输出中断: {stream_err}]")
        return "".join(chunks)
    if reasoning and stream_err is None:
        text = "".join(reasoning).strip()
        if on_chunk:
            _emit_note_once()
            on_chunk("> ⚠️ 模型未输出正文，以下为其思考过程（可在模型设置中关闭思考或调大输出上限）：\n\n")
        chunks.append(text)
        if on_chunk:
            on_chunk(text)
        return text

    fallback_cfg = {**cfg, "reasoning_effort": cur_effort}
    res = chat_completion(cur_messages, config=fallback_cfg, temperature=temperature, max_tokens=cur_max, timeout=timeout)
    text = res.get("content", "")
    if text and on_chunk:
        _emit_note_once()
        on_chunk(text)
    return text
