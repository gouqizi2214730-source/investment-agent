"""OpenAI-compatible and Anthropic LLM client (completion, SSE streaming, model listing, connection test)."""
from __future__ import annotations

import json
import re
from typing import Any, Iterator

import requests

from ia_desktop.llm.presets import ensure_resolved
from ia_desktop.net.http_client import http_request, http_stream, raise_for_status_with_detail
from ia_desktop.net.proxy import requests_session_candidates

# Hookable transport bindings (forwardable from llm_providers facade for unit tests)
_http_request = http_request
_http_stream = http_stream


def _session_candidates(url: str) -> list[tuple[bool, dict[str, str] | None]]:
    """Compatibility helper returning ``[(trust_env, proxies)]`` from the unified proxy layer."""
    return [(trust_env, proxies) for _label, trust_env, proxies in requests_session_candidates(url)]


def _sanitize_api_key(raw: Any) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", "", str(raw or "")).strip() or "local"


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

    if api_style == "anthropic":
        url = base_url if base_url.endswith("/messages") else f"{base_url}/v1/messages"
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
        resp = _http_request(
            "POST",
            url,
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json_body=payload,
            timeout=timeout,
        )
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
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    resp = _http_request("POST", url, headers=headers, json_body=payload, timeout=timeout)
    if resp.status_code == 400:
        # 兼容部分本地网关或推理模型 (o1/o3/gpt-5 等) 拒绝 temperature/max_tokens 参数的场景
        minimal_payload = {"model": model, "messages": messages}
        resp2 = _http_request("POST", url, headers=headers, json_body=minimal_payload, timeout=timeout)
        if resp2.status_code < 400:
            resp = resp2
    raise_for_status_with_detail(resp)
    data = resp.json()
    choices = data.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], dict):
        msg_obj = choices[0].get("message") or {}
        content = msg_obj.get("content") or msg_obj.get("reasoning_content") or ""
    return {"content": content, "model": data.get("model", model), "raw": data}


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
    try:
        res = chat_completion(
            [{"role": "user", "content": "Reply with OK."}],
            config=cfg,
            temperature=0.0,
            max_tokens=16,
            timeout=20,
        )
        return {
            "ok": True,
            "provider": cfg.get("provider"),
            "model": res.get("model"),
            "reply": res.get("content", "").strip() or "OK",
        }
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


def _iter_sse_json(resp: requests.Response) -> Iterator[dict[str, Any]]:
    for raw_line in resp.iter_lines(decode_unicode=True):
        if not raw_line:
            continue
        line = raw_line.strip()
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

    chunks: list[str] = []
    reasoning: list[str] = []

    def _emit(piece: str) -> None:
        chunks.append(piece)
        if on_chunk:
            on_chunk(piece)

    stream_err: Exception | None = None
    try:
        if api_style == "anthropic":
            url = base_url if base_url.endswith("/messages") else f"{base_url}/v1/messages"
            payload: dict[str, Any] = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": [{"role": "user", "content": prompt}],
                "stream": True,
            }
            if system_prompt:
                payload["system"] = system_prompt
            with _http_stream(
                "POST",
                url,
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json_body=payload,
                timeout=timeout,
            ) as resp:
                raise_for_status_with_detail(resp)
                for evt in _iter_sse_json(resp):
                    if evt.get("type") == "content_block_delta":
                        delta_obj = evt.get("delta") or {}
                        if delta_obj.get("text"):
                            _emit(delta_obj["text"])
                        elif delta_obj.get("thinking"):
                            reasoning.append(delta_obj["thinking"])
        else:
            url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
            with _http_stream(
                "POST",
                url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json_body={"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": True},
                timeout=timeout,
            ) as resp:
                raise_for_status_with_detail(resp)
                ctype = (resp.headers.get("content-type") or "").lower()
                if "application/json" in ctype and "event-stream" not in ctype:
                    data = resp.json()
                    choices = data.get("choices") or []
                    msg_obj = (choices[0].get("message") or {}) if choices and isinstance(choices[0], dict) else {}
                    content = msg_obj.get("content") or msg_obj.get("reasoning_content") or ""
                    if content:
                        _emit(content)
                        return content
                else:
                    for evt in _iter_sse_json(resp):
                        choices = evt.get("choices") or []
                        if choices and isinstance(choices[0], dict):
                            delta_obj = choices[0].get("delta") or {}
                            if delta_obj.get("content"):
                                _emit(delta_obj["content"])
                            elif delta_obj.get("reasoning_content"):
                                reasoning.append(delta_obj["reasoning_content"])
    except Exception as exc:
        stream_err = exc

    if chunks:
        if stream_err is not None:
            _emit(f"\n\n[流式输出中断: {stream_err}]")
        return "".join(chunks)
    if reasoning and stream_err is None:
        text = "".join(reasoning)
        _emit(text)
        return text

    res = chat_completion(messages, config=cfg, temperature=temperature, max_tokens=max_tokens, timeout=timeout)
    text = res.get("content", "")
    if text and on_chunk:
        on_chunk(text)
    return text
