"""Dynamic cloud model catalog manager backed by https://models.dev/api.json."""

import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import time
from typing import Any, Dict, List, Optional

import httpx

from backend.db import get_app_data_dir

MODELS_DEV_URL = "https://models.dev/api.json"
CACHE_TTL_SECONDS = 24 * 60 * 60
FETCH_TIMEOUT_SECONDS = 4.0

SUPPORTED_CLOUD_PROVIDERS = (
    "google",
    "openai",
    "anthropic",
    "groq",
    "deepseek",
    "openrouter",
    "mistral",
)

_NON_TEXT_MODEL_KEYWORDS = (
    "embedding",
    "tts",
    "whisper",
    "transcribe",
    "prompt-guard",
    "nano-banana",
    "lyria",
    "-image",
    "deep-research",
    "live-preview",
)


def is_text_generation_model(model_id: str, model_meta: Dict[str, Any]) -> bool:
    """Return True if a models.dev entry is a text-generation chat model."""
    if not isinstance(model_meta, dict):
        return False
    mid = str(model_meta.get("id") or model_id).lower()
    if any(kw in mid for kw in _NON_TEXT_MODEL_KEYWORDS):
        return False
    family = str(model_meta.get("family") or "").lower()
    if any(kw in family for kw in _NON_TEXT_MODEL_KEYWORDS):
        return False
    if model_meta.get("tool_call") is False:
        return False
    modalities = model_meta.get("modalities")
    if isinstance(modalities, dict):
        inputs = modalities.get("input")
        outputs = modalities.get("output")
        if isinstance(inputs, list) and "text" not in inputs:
            return False
        if isinstance(outputs, list) and "text" not in outputs:
            return False
    return True


def filter_text_catalog(catalog: Dict[str, Any]) -> Dict[str, Any]:
    """Return a shallow copy of the catalog keeping only text-generation chat models."""
    if not isinstance(catalog, dict):
        return {}
    filtered: Dict[str, Any] = {}
    for pid, pdata in catalog.items():
        if not isinstance(pdata, dict):
            continue
        models = pdata.get("models")
        if isinstance(models, dict):
            kept_models = {
                mid: meta
                for mid, meta in models.items()
                if is_text_generation_model(mid, meta)
            }
            filtered[pid] = {**pdata, "models": kept_models}
        else:
            filtered[pid] = pdata
    return filtered

DEFAULT_PROVIDER_BASE_URLS: Dict[str, Optional[str]] = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "deepseek": "https://api.deepseek.com",
    "openrouter": "https://openrouter.ai/api/v1",
    "mistral": "https://api.mistral.ai/v1",
}

NPM_TO_LANGCHAIN_BINDING: Dict[str, str] = {
    "@ai-sdk/google": "google",
    "@ai-sdk/anthropic": "anthropic",
    "@ai-sdk/openai": "openai_compatible",
    "@ai-sdk/groq": "openai_compatible",
    "@ai-sdk/deepseek": "openai_compatible",
    "@openrouter/ai-sdk-provider": "openai_compatible",
    "@ai-sdk/mistral": "openai_compatible",
    "@ai-sdk/openai-compatible": "openai_compatible",
}


def get_default_cache_path() -> Path:
    """Return %LOCALAPPDATA%\\FixAI\\models.dev.json."""
    return get_app_data_dir() / "models.dev.json"


def get_default_fallback_path() -> Path:
    """Return the bundled iteration_2/config/models.dev.fallback.json path."""
    return Path(__file__).resolve().parent.parent / "config" / "models.dev.fallback.json"


def is_supported_cloud_provider(provider_id: str, entry: Dict[str, Any]) -> bool:
    """Return True for curated providers or OpenAI-compatible models.dev entries with a concrete api URL."""
    if not isinstance(entry, dict):
        return False
    pid = provider_id.strip().lower()
    models = entry.get("models")
    if not isinstance(models, dict) or not any(
        is_text_generation_model(mid, meta) for mid, meta in models.items()
    ):
        return False
    if pid in SUPPORTED_CLOUD_PROVIDERS:
        return True
    npm_pkg = str(entry.get("npm", "")).strip()
    api_url = str(entry.get("api") or DEFAULT_PROVIDER_BASE_URLS.get(pid) or "").strip()
    if npm_pkg not in NPM_TO_LANGCHAIN_BINDING:
        return False
    if not api_url or "${" in api_url:
        return False
    return api_url.startswith(("http://", "https://"))


def resolve_langchain_binding(provider_id: str, provider_entry: Dict[str, Any]) -> str:
    """Map a models.dev provider entry (`npm` package or ID) to a LangChain binding."""
    npm_pkg = str(provider_entry.get("npm", "")).strip()
    if npm_pkg in NPM_TO_LANGCHAIN_BINDING:
        return NPM_TO_LANGCHAIN_BINDING[npm_pkg]

    pid = provider_id.strip().lower()
    if pid == "google":
        return "google"
    if pid == "anthropic":
        return "anthropic"
    return "openai_compatible"


@dataclass(frozen=True)
class CatalogLoadResult:
    """Catalog payload paired with the source it was loaded from."""

    catalog: Dict[str, Any]
    source: str  # "remote" | "cache" | "fallback"


class ModelsDevManager:
    """Fetches, atomically caches, and resolves cloud providers/models from models.dev."""

    def __init__(
        self,
        cache_path: Optional[Path] = None,
        fallback_path: Optional[Path] = None,
        api_url: str = MODELS_DEV_URL,
        cache_ttl_seconds: int = CACHE_TTL_SECONDS,
        fetch_timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
    ) -> None:
        self.cache_path = Path(cache_path) if cache_path is not None else get_default_cache_path()
        self.fallback_path = (
            Path(fallback_path) if fallback_path is not None else get_default_fallback_path()
        )
        self.api_url = api_url
        self.cache_ttl_seconds = cache_ttl_seconds
        self.fetch_timeout_seconds = fetch_timeout_seconds
        self._refresh_task: Optional[asyncio.Task] = None

    async def start_background_refresh(
        self, interval_seconds: Optional[float] = None
    ) -> asyncio.Task:
        """Fetch models.dev immediately on launch and refresh every 24 hours."""
        self.stop_background_refresh()
        period = float(interval_seconds if interval_seconds is not None else self.cache_ttl_seconds)

        async def _loop() -> None:
            await self.aget_catalog(force_refresh=True)
            while True:
                await asyncio.sleep(period)
                await self.aget_catalog(force_refresh=True)

        self._refresh_task = asyncio.create_task(_loop())
        return self._refresh_task

    def stop_background_refresh(self) -> None:
        """Cancel the recurring models.dev refresh task if active."""
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = None

    def is_cache_fresh(self) -> bool:
        """Return True if the local cache exists and is newer than cache_ttl_seconds."""
        if not self.cache_path.is_file():
            return False
        age = time.time() - self.cache_path.stat().st_mtime
        return age < self.cache_ttl_seconds

    def _write_cache_atomic(self, catalog: Dict[str, Any]) -> None:
        """Write catalog JSON atomically to local cache."""
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.cache_path.with_suffix(".json.tmp")
        payload = json.dumps(catalog, indent=2)
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.cache_path)

    def load_cache(self) -> Optional[Dict[str, Any]]:
        """Load cached models.dev JSON if present and valid."""
        if not self.cache_path.is_file():
            return None
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def load_fallback(self) -> Dict[str, Any]:
        """Load the shipped bundled models.dev.fallback.json catalog."""
        data = json.loads(self.fallback_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid models.dev fallback catalog in {self.fallback_path}")
        return data

    def fetch_remote(self) -> Optional[Dict[str, Any]]:
        """Synchronously fetch models.dev/api.json with the configured 4-second timeout."""
        try:
            with httpx.Client(timeout=self.fetch_timeout_seconds) as client:
                response = client.get(self.api_url)
                response.raise_for_status()
                data = response.json()
                return data if isinstance(data, dict) and data else None
        except Exception:
            return None

    async def afetch_remote(self) -> Optional[Dict[str, Any]]:
        """Asynchronously fetch models.dev/api.json with the configured 4-second timeout."""
        try:
            async with httpx.AsyncClient(timeout=self.fetch_timeout_seconds) as client:
                response = await client.get(self.api_url)
                response.raise_for_status()
                data = response.json()
                return data if isinstance(data, dict) and data else None
        except Exception:
            return None

    def get_catalog(self, force_refresh: bool = False) -> CatalogLoadResult:
        """Load catalog using: fresh cache -> remote fetch -> stale cache -> bundled fallback."""
        if not force_refresh and self.is_cache_fresh():
            cached = self.load_cache()
            if cached is not None:
                return CatalogLoadResult(catalog=cached, source="cache")

        remote = self.fetch_remote()
        if remote is not None:
            try:
                self._write_cache_atomic(remote)
            except OSError:
                pass
            return CatalogLoadResult(catalog=remote, source="remote")

        cached = self.load_cache()
        if cached is not None:
            return CatalogLoadResult(catalog=cached, source="cache")

        return CatalogLoadResult(catalog=self.load_fallback(), source="fallback")

    async def aget_catalog(self, force_refresh: bool = False) -> CatalogLoadResult:
        """Async version of get_catalog()."""
        if not force_refresh and self.is_cache_fresh():
            cached = self.load_cache()
            if cached is not None:
                return CatalogLoadResult(catalog=cached, source="cache")

        remote = await self.afetch_remote()
        if remote is not None:
            try:
                self._write_cache_atomic(remote)
            except OSError:
                pass
            return CatalogLoadResult(catalog=remote, source="remote")

        cached = self.load_cache()
        if cached is not None:
            return CatalogLoadResult(catalog=cached, source="cache")

        return CatalogLoadResult(catalog=self.load_fallback(), source="fallback")

    def get_provider_config(
        self,
        provider_id: str,
        catalog: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return normalized provider metadata and LangChain binding for a provider ID."""
        pid = provider_id.strip().lower()
        data = catalog if catalog is not None else self.get_catalog().catalog
        entry = data.get(pid)
        if not isinstance(entry, dict):
            return None

        base_url = entry.get("api") or DEFAULT_PROVIDER_BASE_URLS.get(pid)
        return {
            "id": pid,
            "name": entry.get("name", pid.title()),
            "npm": entry.get("npm", ""),
            "langchain_binding": resolve_langchain_binding(pid, entry),
            "base_url": base_url,
            "models": entry.get("models", {}),
        }

    def list_providers(
        self,
        catalog: Optional[Dict[str, Any]] = None,
        supported_only: bool = True,
    ) -> List[Dict[str, Any]]:
        """List available cloud providers from the catalog."""
        data = catalog if catalog is not None else self.get_catalog().catalog
        if supported_only:
            curated = [pid for pid in SUPPORTED_CLOUD_PROVIDERS if pid in data]
            extra = sorted(
                (
                    pid
                    for pid, entry in data.items()
                    if pid not in SUPPORTED_CLOUD_PROVIDERS
                    and is_supported_cloud_provider(pid, entry)
                ),
                key=lambda pid: str((data.get(pid) or {}).get("name") or pid).lower(),
            )
            provider_ids = curated + extra
        else:
            provider_ids = list(data.keys())
        providers: List[Dict[str, Any]] = []
        for pid in provider_ids:
            cfg = self.get_provider_config(pid, catalog=data)
            if cfg is not None:
                providers.append(
                    {
                        "id": cfg["id"],
                        "name": cfg["name"],
                        "langchain_binding": cfg["langchain_binding"],
                        "base_url": cfg["base_url"],
                        "model_count": len(cfg["models"]),
                    }
                )
        return providers

    def list_models(
        self,
        provider_id: str,
        catalog: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """List models for a specific cloud provider."""
        cfg = self.get_provider_config(provider_id, catalog=catalog)
        if cfg is None:
            return []
        models_dict = cfg.get("models") or {}
        items: List[Dict[str, Any]] = []
        for model_id, model_meta in models_dict.items():
            if not is_text_generation_model(model_id, model_meta):
                continue
            items.append(
                {
                    "id": model_meta.get("id", model_id),
                    "name": model_meta.get("name", model_id),
                    "reasoning": bool(model_meta.get("reasoning", False)),
                    "tool_call": bool(model_meta.get("tool_call", True)),
                    "limit": model_meta.get("limit", {}),
                }
            )
        return items
