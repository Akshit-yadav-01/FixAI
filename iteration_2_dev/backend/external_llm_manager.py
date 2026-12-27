"""Client manager for user-managed external local LLM servers (Ollama, LM Studio, LocalAI)."""

from typing import Any, Dict, List, Optional

import httpx
from langchain_openai import ChatOpenAI

from backend.credentials import get_api_key

DEFAULT_EXTERNAL_ENDPOINTS: Dict[str, str] = {
    "ollama": "http://localhost:11434/v1",
    "lm_studio": "http://localhost:1234/v1",
    "localai": "http://localhost:8080/v1",
}


def normalize_base_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible external local base URL."""
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("External local base_url must not be empty.")
    return cleaned


def _build_auth_headers(api_key: Optional[str]) -> Dict[str, str]:
    token = (api_key or "").strip()
    if not token:
        token = get_api_key("external_local") or ""
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def _extract_model_ids(payload: Any) -> List[str]:
    """Extract model IDs from OpenAI `/v1/models` or Ollama `/api/tags` responses."""
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get("data"), list):
        return [
            str(item["id"])
            for item in payload["data"]
            if isinstance(item, dict) and item.get("id")
        ]
    if isinstance(payload.get("models"), list):
        return [
            str(item.get("id") or item.get("name"))
            for item in payload["models"]
            if isinstance(item, dict) and (item.get("id") or item.get("name"))
        ]
    return []


class ExternalLLMManager:
    """Interacts with user-managed OpenAI-compatible local inference servers."""

    def __init__(self, timeout_seconds: float = 4.0) -> None:
        self.timeout_seconds = timeout_seconds

    def get_chat_model(
        self,
        model_name: str,
        base_url: str,
        api_key: str = "",
        temperature: float = 0.0,
    ) -> ChatOpenAI:
        """Instantiate a LangChain ChatOpenAI client bound to an external local server."""
        normalized_url = normalize_base_url(base_url)
        resolved_key = api_key.strip() if api_key else ""
        if not resolved_key:
            resolved_key = get_api_key("external_local") or "local_proxy"
        return ChatOpenAI(
            base_url=normalized_url,
            api_key=resolved_key,
            model=model_name,
            temperature=temperature,
        )

    def list_models(
        self,
        base_url: str,
        api_key: Optional[str] = None,
    ) -> List[str]:
        """Synchronously query `{base_url}/models` for available model names."""
        normalized_url = normalize_base_url(base_url)
        headers = _build_auth_headers(api_key)
        with httpx.Client(timeout=self.timeout_seconds) as client:
            response = client.get(f"{normalized_url}/models", headers=headers)
            response.raise_for_status()
            return _extract_model_ids(response.json())

    async def alist_models(
        self,
        base_url: str,
        api_key: Optional[str] = None,
    ) -> List[str]:
        """Asynchronously query `{base_url}/models` for available model names."""
        normalized_url = normalize_base_url(base_url)
        headers = _build_auth_headers(api_key)
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.get(f"{normalized_url}/models", headers=headers)
            response.raise_for_status()
            return _extract_model_ids(response.json())

    def check_health(self, base_url: str, api_key: Optional[str] = None) -> bool:
        """Return True if the external local endpoint responds to `/models`."""
        try:
            normalized_url = normalize_base_url(base_url)
            headers = _build_auth_headers(api_key)
            with httpx.Client(timeout=self.timeout_seconds) as client:
                response = client.get(f"{normalized_url}/models", headers=headers)
                return response.status_code == 200
        except Exception:
            return False

    async def acheck_health(self, base_url: str, api_key: Optional[str] = None) -> bool:
        """Async check whether the external local endpoint responds to `/models`."""
        try:
            normalized_url = normalize_base_url(base_url)
            headers = _build_auth_headers(api_key)
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.get(f"{normalized_url}/models", headers=headers)
                return response.status_code == 200
        except Exception:
            return False

    async def adetect_running_servers(self) -> List[Dict[str, Any]]:
        """Probe standard Ollama, LM Studio, and LocalAI endpoints for running instances."""
        discovered: List[Dict[str, Any]] = []
        for server_type, endpoint in DEFAULT_EXTERNAL_ENDPOINTS.items():
            try:
                models = await self.alist_models(endpoint)
                discovered.append(
                    {
                        "type": server_type,
                        "base_url": endpoint,
                        "models": models,
                    }
                )
            except Exception:
                continue
        return discovered
