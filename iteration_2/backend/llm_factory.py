"""Unified LLM factory and 1-token smoke tests across Cloud, External Local, and Offline modes."""

import asyncio
import time
from typing import Any, Dict, List, Optional, Set, Tuple, Type, TypeVar
import weakref

import httpx

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI
from pydantic import BaseModel

from backend.credentials import get_api_key
from backend.external_llm_manager import ExternalLLMManager, validate_outbound_url
from backend.models_dev_manager import DEFAULT_PROVIDER_BASE_URLS, ModelsDevManager

_TModel = TypeVar("_TModel", bound=BaseModel)
_BUILTIN_OFFLINE_IDS: Set[int] = set()


class SmokeTestResult(BaseModel):
    """Result of running a 1-token connectivity/auth smoke test."""

    ok: bool
    latency_ms: float = 0.0
    response_preview: str = ""
    error: Optional[str] = None


def _resolve_cloud_provider_settings(
    provider_id: str,
    model_name: str,
    base_url: str,
) -> tuple[str, str]:
    """Resolve normalized provider_id and base_url from models.dev if needed."""
    pid = provider_id.strip().lower()
    if not pid:
        lower_model = model_name.lower()
        if "gemini" in lower_model:
            pid = "google"
        elif "claude" in lower_model:
            pid = "anthropic"
        else:
            pid = "openai"

    resolved_url = base_url.strip()
    if not resolved_url and pid not in ("google", "anthropic"):
        resolved_url = DEFAULT_PROVIDER_BASE_URLS.get(pid) or ""
        if not resolved_url:
            try:
                mgr = ModelsDevManager()
                cached_catalog = mgr.load_cache() or mgr.load_fallback()
                cfg = mgr.get_provider_config(pid, catalog=cached_catalog)
                if cfg and cfg.get("base_url"):
                    resolved_url = str(cfg["base_url"])
            except Exception:
                pass
    return (pid, resolved_url)


def _resolve_model_catalog_meta(pid: str, model_name: str) -> Dict[str, Any]:
    """Read cached or fallback models.dev metadata for (pid, model_name) without blocking on network."""
    try:
        mgr = ModelsDevManager()
        catalog = mgr.load_cache() or mgr.load_fallback()
        provider = catalog.get(pid) if isinstance(catalog, dict) else None
        models = provider.get("models") if isinstance(provider, dict) else None
        if isinstance(models, dict):
            if model_name in models and isinstance(models[model_name], dict):
                return models[model_name]
            lower = model_name.strip().lower()
            for key, val in models.items():
                if isinstance(val, dict) and (
                    str(key).lower() == lower or str(val.get("id", "")).lower() == lower
                ):
                    return val
    except Exception:
        pass
    return {}


def _supports_reasoning(model_name: str, meta: Dict[str, Any]) -> bool:
    """Return True when a cloud model supports thinking/reasoning mode."""
    if "reasoning" in meta:
        return bool(meta["reasoning"])
    lower = model_name.strip().lower()
    return any(
        tok in lower
        for tok in (
            "o1",
            "o3",
            "o4",
            "gpt-5",
            "gpt-oss",
            "gemini-2.5",
            "gemini-3",
            "gemini-4",
            "claude-3-7",
            "claude-4",
            "claude-sonnet-4",
            "claude-opus-4",
            "claude-haiku-4",
            "deepseek-reasoner",
            "deepseek-r1",
            "qwq",
        )
    )


def _build_thinking_and_temp(
    pid: str,
    model_name: str,
    temperature: float,
) -> Tuple[Dict[str, Any], bool, bool]:
    """Return (provider_thinking_kwargs, include_temperature, thinking_enabled)."""
    meta = _resolve_model_catalog_meta(pid, model_name)
    reasoning_on = _supports_reasoning(model_name, meta)
    allows_temp = meta.get("temperature", True) is not False
    if not reasoning_on:
        return ({}, allows_temp, False)

    lower = model_name.strip().lower()
    if pid == "google":
        if any(tok in lower for tok in ("gemini-3", "gemini-4")):
            return ({"thinking_level": "high"}, allows_temp, True)
        return ({"thinking_budget": -1}, allows_temp, True)

    if pid == "anthropic":
        if any(tok in lower for tok in ("4-6", "4.6", "4-7", "4.7", "claude-5", "sonnet-5", "opus-5")):
            return ({"reasoning_effort": "high"}, False, True)
        return ({"thinking": {"type": "enabled", "budget_tokens": 2048}, "max_tokens": 8192}, False, True)

    if pid == "openai":
        return ({"reasoning_effort": "high"}, allows_temp, True)

    if pid in ("groq", "openrouter") and "gpt-oss" in lower:
        return ({"reasoning_effort": "high"}, allows_temp, True)

    # Models that enable reasoning natively (e.g., deepseek-reasoner) without OpenAI reasoning_effort
    return ({}, allows_temp, True)


def get_chat_model(
    execution_mode: str,
    model_name: str,
    provider_id: str = "",
    api_key: str = "",
    base_url: str = "",
    port: Optional[int] = None,
    temperature: float = 0.0,
) -> BaseChatModel:
    """Unified factory instantiating LangChain chat models across all 3 execution modes."""
    mode = execution_mode.strip().lower()

    if mode == "cloud":
        pid, resolved_url = _resolve_cloud_provider_settings(provider_id, model_name, base_url)
        resolved_key = api_key.strip() if api_key else (get_api_key(pid) or "")
        if not resolved_key:
            raise ValueError(f"Missing API key for cloud provider '{pid}'.")

        thinking_kwargs, include_temp, _ = _build_thinking_and_temp(pid, model_name, temperature)

        if pid == "google":
            if any(ch in model_name for ch in ("/", "?", "#", "\\")) or ".." in model_name:
                raise ValueError(f"Invalid Google model name '{model_name}'.")
            kwargs: Dict[str, Any] = {
                "model": model_name,
                "google_api_key": resolved_key,
                "timeout": 60.0,
                "max_retries": 2,
                **thinking_kwargs,
            }
            if include_temp:
                kwargs["temperature"] = temperature
            return ChatGoogleGenerativeAI(**kwargs)
        if pid == "anthropic":
            kwargs = {
                "model": model_name,
                "anthropic_api_key": resolved_key,
                "default_request_timeout": 60.0,
                "max_retries": 2,
                **thinking_kwargs,
            }
            if include_temp:
                kwargs["temperature"] = temperature
            return ChatAnthropic(**kwargs)
        safe_base_url: Optional[str] = None
        if resolved_url:
            safe_base_url = validate_outbound_url(resolved_url, allow_http_loopback=False)
        kwargs = {
            "model": model_name,
            "api_key": resolved_key,
            "base_url": safe_base_url,
            "request_timeout": 60.0,
            "max_retries": 2,
            **thinking_kwargs,
        }
        if include_temp:
            kwargs["temperature"] = temperature
        return ChatOpenAI(**kwargs)

    if mode == "external_local":
        return ExternalLLMManager().get_chat_model(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            temperature=temperature,
        )

    if mode == "builtin_offline":
        if port is None:
            raise ValueError("port must be provided for builtin_offline mode")
        model = ChatOpenAI(
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key=api_key or "local_offline",
            model=model_name,
            temperature=temperature,
        )
        obj_id = id(model)
        _BUILTIN_OFFLINE_IDS.add(obj_id)
        try:
            weakref.finalize(model, _BUILTIN_OFFLINE_IDS.discard, obj_id)
        except TypeError:
            pass
        return model

    raise ValueError(f"Unknown execution mode: {execution_mode}")


def is_builtin_offline_llm(llm: Any) -> bool:
    """Return True if the LLM instance was created for managed llama-server.exe."""
    return id(llm) in _BUILTIN_OFFLINE_IDS


def extract_message_text(resp_or_content: Any) -> str:
    """Extract plain text via LangChain's `.text` property, with fallback for mock objects."""
    if hasattr(resp_or_content, "text"):
        text_val = getattr(resp_or_content, "text")
        if isinstance(text_val, str):
            return text_val
        if callable(text_val):
            return str(text_val())
        return str(text_val)
    content = getattr(resp_or_content, "content", resp_or_content)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block if isinstance(block, str) else block["text"]
            for block in content
            if isinstance(block, str)
            or (
                isinstance(block, dict)
                and block.get("type") in (None, "text")
                and isinstance(block.get("text"), str)
            )
        ]
        if parts:
            return "".join(parts)
    return str(content)


def _extract_json_payload(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


async def invoke_structured_json(
    llm: Any,
    schema: Type[_TModel],
    messages: List[BaseMessage],
) -> _TModel:
    """Invoke structured output, using JSON Schema response_format for llama-server.exe."""
    if is_builtin_offline_llm(llm):
        runnable = llm.bind(
            response_format={"type": "json_object", "schema": schema.model_json_schema()}
        )
        resp = await runnable.ainvoke(messages)
        raw = extract_message_text(resp)
        return schema.model_validate_json(_extract_json_payload(raw))

    runnable = llm.with_structured_output(schema)
    return await runnable.ainvoke(messages)


def _sanitize_error_message(exc: Exception, secret: str) -> str:
    """Ensure no API key string can leak into returned smoke test errors."""
    msg = str(exc)
    if secret and secret in msg:
        msg = msg.replace(secret, "[REDACTED]")
    return msg


async def arun_smoke_test(
    execution_mode: str,
    model_name: str,
    provider_id: str = "",
    api_key: str = "",
    base_url: str = "",
    port: Optional[int] = None,
    timeout: float = 15.0,
) -> SmokeTestResult:
    """Execute a minimal 1-token smoke test against the configured AI engine."""
    started = time.perf_counter()
    try:
        llm = get_chat_model(
            execution_mode=execution_mode,
            model_name=model_name,
            provider_id=provider_id,
            api_key=api_key,
            base_url=base_url,
            port=port,
            temperature=0.0,
        )
        # Bind a minimal output token cap ONLY when thinking/reasoning is inactive
        # (1-token caps conflict with thinking/reasoning token budgets on Gemini, Claude, and GPT-5/o-series).
        thinking_enabled = False
        resolved_pid = provider_id.strip().lower()
        if execution_mode.strip().lower() == "cloud":
            resolved_pid, _ = _resolve_cloud_provider_settings(provider_id, model_name, base_url)
            _, _, thinking_enabled = _build_thinking_and_temp(resolved_pid, model_name, 0.0)

        runnable: Any = llm
        if not thinking_enabled:
            try:
                if execution_mode == "cloud" and resolved_pid == "google":
                    runnable = llm.bind(max_output_tokens=1)
                else:
                    runnable = llm.bind(max_tokens=1)
            except Exception:
                runnable = llm

        effective_timeout = max(timeout, 25.0) if (thinking_enabled and timeout >= 5.0) else timeout
        response = await asyncio.wait_for(
            runnable.ainvoke([HumanMessage(content="Reply with ok.")]),
            timeout=effective_timeout,
        )
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        preview = extract_message_text(response)
        return SmokeTestResult(
            ok=True,
            latency_ms=elapsed_ms,
            response_preview=preview[:64],
        )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return SmokeTestResult(
            ok=False,
            latency_ms=elapsed_ms,
            error=_sanitize_error_message(exc, api_key),
        )


async def arun_tavily_smoke_test(
    tavily_key: str,
    timeout: float = 10.0,
) -> SmokeTestResult:
    """Validate a Tavily API key with a minimal live search request."""
    started = time.perf_counter()
    key = (tavily_key or "").strip()
    if not key:
        return SmokeTestResult(ok=False, latency_ms=0.0, error="Missing Tavily API key.")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": key,
                    "query": "Windows troubleshooting health check",
                    "max_results": 1,
                    "search_depth": "basic",
                },
            )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Unexpected response format from Tavily API.")
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return SmokeTestResult(
            ok=True,
            latency_ms=elapsed_ms,
            response_preview="Tavily API key verified",
        )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return SmokeTestResult(
            ok=False,
            latency_ms=elapsed_ms,
            error=_sanitize_error_message(exc, key),
        )


def run_smoke_test(
    execution_mode: str,
    model_name: str,
    provider_id: str = "",
    api_key: str = "",
    base_url: str = "",
    port: Optional[int] = None,
    timeout: float = 15.0,
) -> SmokeTestResult:
    """Synchronous wrapper around `arun_smoke_test`."""
    return asyncio.run(
        arun_smoke_test(
            execution_mode=execution_mode,
            model_name=model_name,
            provider_id=provider_id,
            api_key=api_key,
            base_url=base_url,
            port=port,
            timeout=timeout,
        )
    )
