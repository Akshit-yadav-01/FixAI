"""Client manager for user-managed external local LLM servers (Ollama, LM Studio, LocalAI)."""

import ipaddress
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx
from langchain_openai import ChatOpenAI

from backend.credentials import get_api_key

DEFAULT_EXTERNAL_ENDPOINTS: Dict[str, str] = {
    "ollama": "http://localhost:11434/v1",
    "lm_studio": "http://localhost:1234/v1",
    "localai": "http://localhost:8080/v1",
}


def is_loopback_host(host: str) -> bool:
    """Return True if host is localhost or a loopback IP address."""
    h = host.strip().strip("[]").lower()
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def validate_outbound_url(raw_url: str, *, allow_http_loopback: bool = True) -> str:
    """Validate HTTP(S) outbound URL, blocking cleartext non-loopback and metadata SSRF."""
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("Outbound URL must not be empty.")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Disallowed URL scheme '{scheme}'; only http/https are allowed.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Embedded URL credentials (user:pass@host) are not allowed.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL host must not be empty.")
    if host in ("0.0.0.0", "::"):
        raise ValueError(f"Wildcard host '{host}' is not allowed for outbound requests.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_unspecified:
            raise ValueError(f"Blocked link-local/metadata/unspecified IP: {ip}")
    except ValueError as exc:
        if "Blocked link-local" in str(exc):
            raise
    if scheme == "http" and not (allow_http_loopback and is_loopback_host(host)):
        raise ValueError(f"Refusing cleartext http:// to non-loopback host '{host}'; use https://.")
    return cleaned


def normalize_base_url(base_url: str) -> str:
    """Normalize and validate an OpenAI-compatible external local base URL."""
    return validate_outbound_url(base_url, allow_http_loopback=True)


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
