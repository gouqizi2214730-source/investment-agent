"""LLM provider presets, URL/key normalization, atomic config persistence, and config resolution."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ia_desktop.core.paths import DEFAULT_LLM_CONFIG_PATH, llm_config_path
from ia_desktop.core.storage import atomic_write_json, read_json_file
from ia_desktop.net.proxy import is_local_url

DEFAULT_CONFIG_PATH: Path = DEFAULT_LLM_CONFIG_PATH


def _u(scheme: str, rest: str) -> str:
    return f"{scheme}://{rest}"


VALID_REASONING_EFFORTS: tuple[str, ...] = ("", "auto", "off", "none", "minimal", "low", "medium", "high", "xhigh", "on")


def normalize_reasoning_effort(raw: Any) -> str:
    """Normalize reasoning effort preference (``""`` means auto/default)."""
    val = str(raw or "").strip().lower()
    if val in ("", "auto", "default"):
        return ""
    return val if val in VALID_REASONING_EFFORTS else ""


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
    if custom:
        return Path(custom)
    return DEFAULT_CONFIG_PATH if DEFAULT_CONFIG_PATH != DEFAULT_LLM_CONFIG_PATH else llm_config_path()


def load_llm_config() -> dict[str, Any]:
    data = read_json_file(get_config_path(), default={})
    return data if isinstance(data, dict) else {}


def save_llm_config(config: dict[str, Any]) -> Path:
    path = get_config_path()
    prov = normalize_provider_key(config.get("provider")) or "custom"
    payload = {
        "provider": prov,
        "base_url": normalize_base_url(config.get("base_url")),
        "api_key": str(config.get("api_key") or "").strip(),
        "model": str(config.get("model") or "").strip(),
        "api_style": str(config.get("api_style") or "").strip() or PROVIDER_PRESETS.get(prov, PROVIDER_PRESETS["custom"]).api_style,
        "reasoning_effort": normalize_reasoning_effort(config.get("reasoning_effort")),
    }
    atomic_write_json(path, payload)
    try:
        from ia_desktop.core.config import sync_llm_env_vars

        sync_llm_env_vars(payload)
    except Exception:
        pass
    return path


def resolve_llm_config(
    provider: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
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

    resolved_reasoning = (
        normalize_reasoning_effort(reasoning_effort)
        if reasoning_effort is not None
        else normalize_reasoning_effort(os.environ.get("MODEL_REASONING_EFFORT") or saved.get("reasoning_effort") or "")
    )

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
        "reasoning_effort": resolved_reasoning,
        "is_local": local,
        "complete": len(missing) == 0,
        "missing": missing,
    }


def ensure_resolved(config: dict[str, Any] | None = None) -> dict[str, Any]:
    if not config:
        return resolve_llm_config()
    if "complete" in config and "is_local" in config and "api_style" in config:
        cfg = dict(config)
        cfg["base_url"] = normalize_base_url(cfg.get("base_url"))
        cfg["reasoning_effort"] = normalize_reasoning_effort(cfg.get("reasoning_effort"))
        return cfg
    return resolve_llm_config(
        provider=config.get("provider"),
        base_url=config.get("base_url"),
        api_key=config.get("api_key"),
        model=config.get("model"),
        reasoning_effort=config.get("reasoning_effort"),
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
