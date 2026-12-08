"""Unified LLM provider registry, client, config persistence, and local API server."""
from __future__ import annotations

import ipaddress
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

import requests

DEFAULT_CONFIG_PATH = Path.home() / ".investment-agent" / "llm_config.json"


def _u(scheme: str, rest: str) -> str:
    return f"{scheme}://{rest}"


@dataclass(frozen=True)
class ProviderPreset:
    key: str
    name: str
    base_url: str
    default_model: str
    api_style: str = "openai"
    is_local: bool = False
    requires_api_key: bool = True
    env_key: str = ""
    env_base_url: str = ""


PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    "ollama": ProviderPreset(
        key="ollama",
        name="Ollama (Local)",
        base_url=_u("http", "localhost:11434/v1"),
        default_model="qwen2.5:7b",
        is_local=True,
        requires_api_key=False,
        env_base_url="OLLAMA_BASE_URL",
    ),
    "lmstudio": ProviderPreset(
        key="lmstudio",
        name="LM Studio (Local)",
        base_url=_u("http", "localhost:1234/v1"),
        default_model="local-model",
        is_local=True,
        requires_api_key=False,
        env_base_url="LMSTUDIO_BASE_URL",
    ),
    "vllm": ProviderPreset(
        key="vllm",
        name="vLLM (Local)",
        base_url=_u("http", "localhost:8000/v1"),
        default_model="default",
        is_local=True,
        requires_api_key=False,
        env_base_url="VLLM_BASE_URL",
    ),
    "local_openai": ProviderPreset(
        key="local_openai",
        name="Local OpenAI-Compatible",
        base_url=_u("http", "127.0.0.1:8080/v1"),
        default_model="local-model",
        is_local=True,
        requires_api_key=False,
    ),
    "openai": ProviderPreset(
        key="openai",
        name="OpenAI",
        base_url=_u("https", "api.openai.com/v1"),
        default_model="gpt-4o-mini",
        env_key="OPENAI_API_KEY",
        env_base_url="OPENAI_BASE_URL",
    ),
    "deepseek": ProviderPreset(
        key="deepseek",
        name="DeepSeek",
        base_url=_u("https", "api.deepseek.com/v1"),
        default_model="deepseek-chat",
        env_key="DEEPSEEK_API_KEY",
        env_base_url="DEEPSEEK_BASE_URL",
    ),
    "dashscope": ProviderPreset(
        key="dashscope",
        name="Tongyi Qianwen (DashScope)",
        base_url=_u("https", "dashscope.aliyuncs.com/compatible-mode/v1"),
        default_model="qwen-plus",
        env_key="DASHSCOPE_API_KEY",
        env_base_url="DASHSCOPE_BASE_URL",
    ),
    "zhipu": ProviderPreset(
        key="zhipu",
        name="Zhipu GLM",
        base_url=_u("https", "open.bigmodel.cn/api/paas/v4"),
        default_model="glm-4-flash",
        env_key="ZHIPU_API_KEY",
        env_base_url="ZHIPU_BASE_URL",
    ),
    "siliconflow": ProviderPreset(
        key="siliconflow",
        name="SiliconFlow",
        base_url=_u("https", "api.siliconflow.cn/v1"),
        default_model="Qwen/Qwen2.5-7B-Instruct",
        env_key="SILICONFLOW_API_KEY",
        env_base_url="SILICONFLOW_BASE_URL",
    ),
    "moonshot": ProviderPreset(
        key="moonshot",
        name="Moonshot Kimi",
        base_url=_u("https", "api.moonshot.cn/v1"),
        default_model="moonshot-v1-8k",
        env_key="MOONSHOT_API_KEY",
        env_base_url="MOONSHOT_BASE_URL",
    ),
    "anthropic": ProviderPreset(
        key="anthropic",
        name="Anthropic Claude",
        base_url=_u("https", "api.anthropic.com"),
        default_model="claude-3-5-sonnet-latest",
        api_style="anthropic",
        env_key="ANTHROPIC_API_KEY",
        env_base_url="ANTHROPIC_BASE_URL",
    ),
    "gemini": ProviderPreset(
        key="gemini",
        name="Google Gemini",
        base_url=_u("https", "generativelanguage.googleapis.com/v1beta/openai/"),
        default_model="gemini-2.5-flash",
        env_key="GEMINI_API_KEY",
        env_base_url="GEMINI_BASE_URL",
    ),
    "openrouter": ProviderPreset(
        key="openrouter",
        name="OpenRouter",
        base_url=_u("https", "openrouter.ai/api/v1"),
        default_model="openai/gpt-4o-mini",
        env_key="OPENROUTER_API_KEY",
        env_base_url="OPENROUTER_BASE_URL",
    ),
    "custom": ProviderPreset(
        key="custom",
        name="Custom (OpenAI-Compatible)",
        base_url="",
        default_model="",
        requires_api_key=False,
    ),
}


PROVIDER_ALIASES: dict[str, str] = {
    "ollama (本地)": "ollama",
    "ollama (local)": "ollama",
    "lm studio (本地)": "lmstudio",
    "lm studio (local)": "lmstudio",
    "lm studio": "lmstudio",
    "vllm (本地)": "vllm",
    "vllm (local)": "vllm",
    "local openai-compatible": "local_openai",
    "自定义 openai 兼容": "custom",
    "custom (openai-compatible)": "custom",
    "anthropic claude": "anthropic",
    "google gemini": "gemini",
    "qwen / 通义千问": "dashscope",
    "tongyi qianwen (dashscope)": "dashscope",
    "zhipu glm": "zhipu",
    "智谱 glm": "zhipu",
    "moonshot kimi": "moonshot",
    "siliconflow": "siliconflow",
    "硅基流动": "siliconflow",
}


def normalize_provider_key(raw: str | None) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if s in PROVIDER_PRESETS:
        return s
    if s in PROVIDER_ALIASES:
        return PROVIDER_ALIASES[s]
    for k, p in PROVIDER_PRESETS.items():
        if k in s or p.name.lower() in s:
            return k
    return "custom"


def normalize_base_url(url: str | None) -> str:
    u = re.sub(r"[\x00-\x1f\x7f]+", "", str(url or "")).strip().replace("：", ":").rstrip("/")
    if u.lower().startswith("http://"):
        u = "http://" + u[7:]
    elif u.lower().startswith("https://"):
        u = "https://" + u[8:]
    if u.endswith("/V1"):
        u = u[:-3] + "/v1"
    elif "/V1/" in u:
        u = u.replace("/V1/", "/v1/")
    return u


def get_config_path() -> Path:
    custom = os.environ.get("INVESTMENT_AGENT_LLM_CONFIG", "").strip()
    return Path(custom) if custom else DEFAULT_CONFIG_PATH


def load_llm_config() -> dict[str, Any]:
    path = get_config_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_llm_config(config: dict[str, Any]) -> Path:
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    prov = normalize_provider_key(config.get("provider")) or "custom"
    payload = {
        "provider": prov,
        "base_url": normalize_base_url(config.get("base_url")),
        "api_key": str(config.get("api_key") or "").strip(),
        "model": str(config.get("model") or "").strip(),
        "api_style": str(config.get("api_style") or "").strip() or PROVIDER_PRESETS.get(prov, PROVIDER_PRESETS["custom"]).api_style,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def is_local_url(url: str) -> bool:
    if not url:
        return False
    host = (urlparse(url).hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False


def resolve_llm_config(
    provider: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    saved = load_llm_config()
    raw_provider = (
        provider
        or os.environ.get("MODEL_PROVIDER")
        or saved.get("provider")
        or "custom"
    )
    chosen_provider = normalize_provider_key(raw_provider) or "custom"
    preset = PROVIDER_PRESETS.get(chosen_provider, PROVIDER_PRESETS["custom"])

    resolved_base_url = normalize_base_url(
        base_url
        or os.environ.get("MODEL_BASE_URL")
        or (os.environ.get(preset.env_base_url) if preset.env_base_url else "")
        or saved.get("base_url")
        or preset.base_url
    )

    resolved_model = (
        model
        or os.environ.get("MODEL_NAME")
        or saved.get("model")
        or preset.default_model
    ).strip()

    resolved_key = (
        api_key
        or os.environ.get("MODEL_API_KEY")
        or (os.environ.get(preset.env_key) if preset.env_key else "")
        or saved.get("api_key")
        or ""
    ).strip()

    local = preset.is_local or is_local_url(resolved_base_url)
    if local and not resolved_key:
        resolved_key = "local"

    api_style = preset.api_style
    if chosen_provider == "custom" and "anthropic" in resolved_base_url.lower():
        api_style = "anthropic"

    missing = []
    if not resolved_base_url:
        missing.append("MODEL_BASE_URL")
    if not resolved_model:
        missing.append("MODEL_NAME")
    if not local and preset.requires_api_key and not resolved_key:
        missing.append("MODEL_API_KEY")

    return {
        "provider": chosen_provider,
        "provider_name": preset.name,
        "base_url": resolved_base_url,
        "api_key": resolved_key,
        "model": resolved_model,
        "api_style": api_style,
        "is_local": local,
        "complete": len(missing) == 0,
        "missing": missing,
    }


def _ensure_resolved(config: dict[str, Any] | None = None) -> dict[str, Any]:
    if not config:
        return resolve_llm_config()
    if "complete" in config and "is_local" in config and "api_style" in config:
        cfg = dict(config)
        cfg["base_url"] = normalize_base_url(cfg.get("base_url"))
        return cfg
    return resolve_llm_config(
        provider=config.get("provider"),
        base_url=config.get("base_url"),
        api_key=config.get("api_key"),
        model=config.get("model"),
    )


def list_provider_presets() -> list[dict[str, Any]]:
    return [
        {
            "key": p.key,
            "name": p.name,
            "base_url": p.base_url,
            "default_model": p.default_model,
            "api_style": p.api_style,
            "is_local": p.is_local,
            "requires_api_key": p.requires_api_key,
        }
        for p in PROVIDER_PRESETS.values()
    ]


def _normalize_proxy_url(raw: str | None) -> str:
    p = str(raw or "").strip()
    if not p:
        return ""
    if "://" not in p:
        p = "http://" + p
    p = p.rstrip("/")
    parsed = urlparse(p)
    if parsed.scheme.lower() == "https" and (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}:
        p = "http://" + p[len("https://"):]
    return p


def _extract_error_detail(resp: requests.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("detail") or err.get("msg") or err.get("code")
                if msg:
                    return str(msg).strip()[:320]
            elif err:
                return str(err).strip()[:320]
            for k in ("message", "detail", "msg"):
                if data.get(k):
                    return str(data[k]).strip()[:320]
    except Exception:
        pass
    text = re.sub(r"<[^>]+>", " ", (resp.text or "")).strip()
    text = re.sub(r"\s+", " ", text)
    return text[:320]


def _raise_for_status_with_detail(resp: requests.Response) -> None:
    if resp.status_code < 400:
        return
    detail = _extract_error_detail(resp)
    reason = resp.reason or "Error"
    kind = "Client Error" if resp.status_code < 500 else "Server Error"
    msg = f"{resp.status_code} {kind}: {reason} for url: {resp.url}"
    if detail and detail.lower() != reason.lower():
        msg = f"{msg} | 服务端返回: {detail}"
    raise requests.HTTPError(msg, response=resp)


def _needs_https_retry(url: str, resp: requests.Response) -> bool:
    if not url.startswith("http://") or resp.status_code != 400:
        return False
    body = (resp.text or "").lower()
    return ("https" in body or "tls" in body or "ssl" in body) and (
        "plain http" in body or "http request" in body or "https port" in body or "scheme" in body
    )


def _ca_bundle_verify() -> "str | bool":
    """trust_env=False 时 requests 不再读取 REQUESTS_CA_BUNDLE/CURL_CA_BUNDLE, 这里显式沿用 (企业内网自签 CA 场景)。"""
    for k in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        v = os.environ.get(k, "").strip()
        if v and os.path.exists(v):
            return v
    return True


_GLOBAL_PROXY_LOADED = False


def _global_proxy_setting() -> str:
    """读取数据源页配置的 GLOBAL_PROXY。若用户直接进入模型页 (尚未加载数据源配置), 先懒加载一次配置。"""
    global _GLOBAL_PROXY_LOADED
    if not _GLOBAL_PROXY_LOADED:
        _GLOBAL_PROXY_LOADED = True
        if "GLOBAL_PROXY" not in os.environ:
            try:
                import data_sources  # noqa: WPS433 (延迟导入, 避免循环依赖)

                data_sources.load_data_source_config()
            except Exception:
                pass
    return os.environ.get("GLOBAL_PROXY", "")


def _session_candidates(url: str) -> list[tuple[bool, dict[str, str] | None]]:
    """返回 [(trust_env, explicit_proxies)] 候选序列。
    本机/内网地址 (127.0.0.1/localhost/192.168.x.x 等) 强制 trust_env=False 直连，
    彻底避免 Windows 系统代理 (<local> 不匹配 127.0.0.1) 拦截并触发 400 Invalid HTTP Request。
    """
    if is_local_url(url):
        return [(False, None)]
    candidates: list[tuple[bool, dict[str, str] | None]] = []
    gp = _normalize_proxy_url(_global_proxy_setting())
    if gp:
        if gp.lower().startswith("socks5://"):
            # socks5h: 由代理端解析域名 (requests 需 PySocks; 未安装时抛 InvalidSchema 并自动回退下一线路)
            gp = "socks5h://" + gp[len("socks5://"):]
        if gp.lower().startswith(("http://", "https://", "socks5h://", "socks4://", "socks4a://")):
            candidates.append((False, {"http": gp, "https": gp}))
    candidates.append((True, None))
    candidates.append((False, None))
    return candidates


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: Any = None,
    timeout: int | float = 60,
) -> requests.Response:
    req_headers = {"Accept": "application/json", "Connection": "close"}
    req_headers.update(headers)
    candidates = _session_candidates(url)
    last_exc: Exception | None = None
    for idx, (trust_env, proxies) in enumerate(candidates):
        sess = requests.Session()
        sess.trust_env = trust_env
        if not trust_env:
            sess.verify = _ca_bundle_verify()
        if proxies is not None:
            sess.proxies.update(proxies)
        try:
            resp = sess.request(method, url, headers=req_headers, json=json_body, timeout=timeout)
            if is_local_url(url) and _needs_https_retry(url, resp):
                https_url = "https://" + url[len("http://"):]
                try:
                    resp2 = sess.request(
                        method, https_url, headers=req_headers, json=json_body, timeout=timeout, verify=False
                    )
                    return resp2
                except Exception:
                    return resp
            return resp
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectionError, requests.exceptions.InvalidSchema) as exc:
            last_exc = exc
            if idx + 1 < len(candidates):
                continue
            raise
        finally:
            sess.close()
    assert last_exc is not None
    raise last_exc


@contextmanager
def _http_stream(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: Any = None,
    timeout: int | float = 90,
) -> Iterator[requests.Response]:
    req_headers = {"Accept": "text/event-stream, application/json", "Connection": "close"}
    req_headers.update(headers)
    candidates = _session_candidates(url)
    last_exc: Exception | None = None
    chosen_sess: requests.Session | None = None
    chosen_resp: requests.Response | None = None
    for idx, (trust_env, proxies) in enumerate(candidates):
        sess = requests.Session()
        sess.trust_env = trust_env
        if not trust_env:
            sess.verify = _ca_bundle_verify()
        if proxies is not None:
            sess.proxies.update(proxies)
        try:
            resp = sess.request(method, url, headers=req_headers, json=json_body, timeout=timeout, stream=True)
            chosen_sess = sess
            chosen_resp = resp
            break
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectionError, requests.exceptions.InvalidSchema) as exc:
            sess.close()
            last_exc = exc
            if idx + 1 < len(candidates):
                continue
            raise
        except Exception:
            sess.close()
            raise
    if chosen_resp is None or chosen_sess is None:
        assert last_exc is not None
        raise last_exc
    try:
        yield chosen_resp
    finally:
        try:
            chosen_resp.close()
        finally:
            chosen_sess.close()


def chat_completion(
    messages: list[dict[str, str]],
    config: dict[str, Any] | None = None,
    temperature: float = 0.2,
    max_tokens: int = 1024,
    timeout: int = 60,
) -> dict[str, Any]:
    cfg = _ensure_resolved(config)
    if not cfg.get("complete"):
        raise ValueError(f"Incomplete LLM config, missing: {', '.join(cfg.get('missing', []))}")

    base_url = cfg["base_url"].rstrip("/")
    api_key = re.sub(r"[\x00-\x1f\x7f]+", "", str(cfg["api_key"] or "")).strip() or "local"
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
        _raise_for_status_with_detail(resp)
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
    _raise_for_status_with_detail(resp)
    data = resp.json()
    choices = data.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], dict):
        msg_obj = choices[0].get("message") or {}
        content = msg_obj.get("content") or msg_obj.get("reasoning_content") or ""
    return {"content": content, "model": data.get("model", model), "raw": data}


def list_remote_models(config: dict[str, Any] | None = None, timeout: int = 15) -> list[str]:
    cfg = _ensure_resolved(config)
    base_url = (cfg.get("base_url") or "").rstrip("/")
    if not base_url:
        return []
    if cfg.get("api_style") == "anthropic":
        return [cfg.get("model") or "claude-3-5-sonnet-latest"]
    url = base_url[:-len("/chat/completions")] + "/models" if base_url.endswith("/chat/completions") else f"{base_url}/models"
    api_key = re.sub(r"[\x00-\x1f\x7f]+", "", str(cfg.get("api_key") or "")).strip() or "local"
    headers = {"Authorization": f"Bearer {api_key}"}
    resp = _http_request("GET", url, headers=headers, timeout=timeout)
    _raise_for_status_with_detail(resp)
    data = resp.json()
    return [m["id"] for m in data.get("data", []) if isinstance(m, dict) and "id" in m]


def test_connection(config: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = _ensure_resolved(config)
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


def make_api_handler(default_config: dict[str, Any] | None = None):
    class LocalAPIHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.end_headers()

        def do_GET(self) -> None:
            if self.path == "/health":
                cfg = default_config or resolve_llm_config()
                self._send_json(200, {"status": "ok", "provider": cfg.get("provider"), "model": cfg.get("model")})
                return
            if self.path == "/api/providers":
                self._send_json(200, {"providers": list_provider_presets()})
                return
            if self.path == "/v1/models":
                cfg = default_config or resolve_llm_config()
                models = [{"id": cfg.get("model") or p.default_model, "object": "model", "owned_by": p.key} for p in PROVIDER_PRESETS.values() if p.default_model]
                self._send_json(200, {"object": "list", "data": models})
                return
            if self.path == "/api/update/check":
                try:
                    import updater
                    self._send_json(200, updater.check_for_updates())
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return
            if self.path == "/api/datasources":
                try:
                    import data_sources
                    self._send_json(200, {"datasources": data_sources.list_data_sources(), "registry_mapping": data_sources.get_registry_source_mapping()})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return
            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            if self.path not in ("/v1/chat/completions", "/api/datasources"):
                self._send_json(404, {"error": "Not found"})
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8"))
                if self.path == "/api/datasources":
                    import data_sources
                    action = str(body.get("action", "save")).strip().lower()
                    if action == "save":
                        cfg_data = body.get("config") if isinstance(body.get("config"), dict) else body
                        save_fn = getattr(data_sources, "save_data_source_config", None) or getattr(data_sources, "save_config", None)
                        saved = save_fn(cfg_data) if callable(save_fn) else {}
                        self._send_json(200, {"ok": True, "config": saved})
                    elif action == "test":
                        self._send_json(200, {"ok": True, "results": data_sources.test_all_data_sources()})
                    elif action == "update":
                        group = str(body.get("group") or "all")
                        update_fn = getattr(data_sources, "run_macro_update_with_progress", None) or getattr(data_sources, "run_macro_update")
                        self._send_json(200, {"ok": True, "result": update_fn(group=group)})
                    else:
                        self._send_json(400, {"error": f"Unknown action: {action}"})
                    return
                cfg = resolve_llm_config(
                    provider=body.get("provider"),
                    base_url=body.get("base_url"),
                    api_key=body.get("api_key"),
                    model=body.get("model"),
                )
                result = chat_completion(
                    messages=body.get("messages") or [],
                    config=cfg,
                    temperature=float(body.get("temperature", 0.2)),
                    max_tokens=int(body.get("max_tokens", 1024)),
                )
                self._send_json(
                    200,
                    {
                        "object": "chat.completion",
                        "model": result.get("model"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": result.get("content", "")},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                )
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return LocalAPIHandler


def start_local_api_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    config: dict[str, Any] | None = None,
) -> ThreadingHTTPServer:
    handler = make_api_handler(default_config=config)
    return ThreadingHTTPServer((host, port), handler)

def stream_chat_completion(
    prompt: str,
    system_prompt: str = "You are a helpful macro and investment research assistant.",
    config: dict[str, Any] | None = None,
    on_chunk: Any = None,
    temperature: float = 0.2,
    max_tokens: int = 1024,
    timeout: int = 90,
) -> str:
    cfg = _ensure_resolved(config)
    if not cfg.get("complete"):
        raise ValueError(f"Incomplete LLM config, missing: {', '.join(cfg.get('missing', []))}")
    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    base_url = cfg["base_url"].rstrip("/")
    api_key = re.sub(r"[\x00-\x1f\x7f]+", "", str(cfg["api_key"] or "")).strip() or "local"
    model = cfg["model"]
    api_style = cfg.get("api_style", "openai")

    # 已推送给界面的分片: 一旦开始输出, 中途异常时不再整段重发 (避免界面内容重复), 而是保留已输出内容并提示中断
    chunks: list[str] = []
    reasoning: list[str] = []

    def _emit(piece: str) -> None:
        chunks.append(piece)
        if on_chunk:
            on_chunk(piece)

    def _iter_sse(resp: requests.Response) -> Iterator[dict[str, Any]]:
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
                _raise_for_status_with_detail(resp)
                for evt in _iter_sse(resp):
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
                _raise_for_status_with_detail(resp)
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
                    for evt in _iter_sse(resp):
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
        # 推理模型仅返回思考内容: 直接展示, 避免再整段重新请求一次 (双倍耗时与费用)
        text = "".join(reasoning)
        _emit(text)
        return text

    res = chat_completion(messages, config=cfg, temperature=temperature, max_tokens=max_tokens, timeout=timeout)
    text = res.get("content", "")
    if text and on_chunk:
        on_chunk(text)
    return text
