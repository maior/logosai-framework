"""LLM Default Configuration — single source of truth for framework LLM settings.

Reads from (in priority order):
  1. ~/.logosai/config.json  (user config, created by `logosai init`)
  2. Environment variables    (LOGOSAI_LLM_PROVIDER, LOGOSAI_LLM_MODEL)
  3. Hardcoded fallback       (google / gemini-2.5-flash-lite)

Usage:
    from logosai.config.llm_defaults import get_default_provider, get_default_model

    # In any framework file — replaces hardcoded "gemini-2.5-flash-lite"
    llm = LLMClient(provider=get_default_provider(), model=get_default_model())

    # Or get all defaults at once
    defaults = get_llm_defaults()
    # {"provider": "google", "model": "gemini-2.5-flash-lite", "temperature": 0.7, ...}
"""

import json
import os
from typing import Dict, Any

# Hardcoded fallback (used only when no config file and no env vars)
_FALLBACK = {
    "provider": "google",
    "model": "gemini-2.5-flash-lite",
    "temperature": 0.7,
    "max_tokens": 4096,
    "base_url": None,   # 온-프렘 OpenAI-호환 endpoint (vLLM/LMStudio/Ollama /v1 등)
    "providers": {},    # 사용자 확장 OpenAI-호환 프로바이더 {name: {base_url, api_key_env}}
}

# Cache (loaded once per process)
_cache: Dict[str, Any] = {}


def _load_config() -> Dict[str, Any]:
    """Load LLM config from file or env, with caching."""
    global _cache
    if _cache:
        return _cache

    config = dict(_FALLBACK)

    # Priority 1: ~/.logosai/config.json
    config_path = os.path.expanduser("~/.logosai/config.json")
    if os.path.exists(config_path):
        try:
            with open(config_path, "r") as f:
                user_config = json.load(f)
            llm_section = user_config.get("llm", {})
            if llm_section.get("provider"):
                config["provider"] = llm_section["provider"]
            if llm_section.get("model"):
                config["model"] = llm_section["model"]
            if llm_section.get("temperature") is not None:
                config["temperature"] = llm_section["temperature"]
            if llm_section.get("max_tokens") is not None:
                config["max_tokens"] = llm_section["max_tokens"]
            if llm_section.get("base_url"):
                config["base_url"] = llm_section["base_url"]
            if llm_section.get("num_ctx"):
                config["num_ctx"] = llm_section["num_ctx"]
            if isinstance(llm_section.get("providers"), dict):
                config["providers"] = llm_section["providers"]
        except Exception:
            pass

    # Priority 2: Environment variables (override config file)
    env_provider = os.environ.get("LOGOSAI_LLM_PROVIDER")
    env_model = os.environ.get("LOGOSAI_LLM_MODEL")
    env_temp = os.environ.get("LOGOSAI_LLM_TEMPERATURE")
    if env_provider:
        config["provider"] = env_provider
    if env_model:
        config["model"] = env_model
    if env_temp:
        try:
            config["temperature"] = float(env_temp)
        except ValueError:
            pass
    env_base_url = os.environ.get("LOGOSAI_LLM_BASE_URL")
    if env_base_url:
        config["base_url"] = env_base_url
    env_num_ctx = os.environ.get("LOGOSAI_LLM_NUM_CTX")
    if env_num_ctx:
        try:
            config["num_ctx"] = int(env_num_ctx)
        except ValueError:
            pass

    _cache = config
    return config


def get_default_provider() -> str:
    """Get default LLM provider (e.g., 'google', 'openai', 'anthropic')."""
    return _load_config()["provider"]


def get_default_model() -> str:
    """Get default LLM model name (e.g., 'gemini-2.5-flash-lite')."""
    return _load_config()["model"]


def get_base_url():
    """Get on-prem OpenAI-호환 endpoint base_url (없으면 None)."""
    return _load_config().get("base_url")


def get_num_ctx():
    """온-프렘 서버의 컨텍스트 크기(토큰) — Ollama 는 요청마다 받지 않으면 기본값(16k)을 넘는 입력 앞부분을 말없이 자른다.
    없으면 None (보내지 않는다)."""
    v = _load_config().get("num_ctx")
    try:
        return int(v) if v else None
    except (TypeError, ValueError):
        return None


def get_extra_providers() -> Dict[str, Any]:
    """사용자 확장 OpenAI-호환 프로바이더 목록 (config llm.providers, 없으면 {})."""
    return dict(_load_config().get("providers") or {})


def get_default_temperature() -> float:
    """Get default temperature."""
    return _load_config()["temperature"]


def get_default_max_tokens() -> int:
    """Get default max tokens."""
    return _load_config()["max_tokens"]


def get_llm_defaults() -> Dict[str, Any]:
    """Get all LLM defaults as dict."""
    return dict(_load_config())


def reload_config():
    """Force reload config (e.g., after config file change)."""
    global _cache
    _cache = {}
    return _load_config()
