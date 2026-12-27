"""Windows Credential Manager integration via `keyring` (`pywin32-ctypes` backend).

All cloud API keys, Tavily keys, external local server bearer tokens, and LangSmith
tokens are stored as Windows Generic Credentials under `FixAI/APIKey/<provider>`.
"""

from typing import Optional

import keyring
from keyring.errors import PasswordDeleteError

CREDENTIAL_PREFIX = "FixAI/APIKey/"
CREDENTIAL_USERNAME = "FixAI"


def _normalize_provider(provider: str) -> str:
    """Normalize and validate a provider identifier."""
    cleaned = provider.strip().lower()
    if not cleaned:
        raise ValueError("Provider name must be a non-empty string.")
    return cleaned


def get_credential_target(provider: str) -> str:
    """Return the canonical Windows Credential Manager target name for a provider."""
    return f"{CREDENTIAL_PREFIX}{_normalize_provider(provider)}"


def write_api_key(provider: str, api_key: str) -> None:
    """Store an API key or bearer token in Windows Credential Manager."""
    cleaned_key = api_key.strip()
    if not cleaned_key:
        raise ValueError("API key must not be empty.")
    target = get_credential_target(provider)
    keyring.set_password(target, CREDENTIAL_USERNAME, cleaned_key)


def get_api_key(provider: str) -> Optional[str]:
    """Retrieve an API key on-demand from Windows Credential Manager."""
    target = get_credential_target(provider)
    secret = keyring.get_password(target, CREDENTIAL_USERNAME)
    if secret is None:
        return None
    cleaned = secret.strip()
    return cleaned if cleaned else None


def delete_api_key(provider: str) -> bool:
    """Delete an API key from Windows Credential Manager.

    Returns True if deleted, False if no credential was stored for that target.
    """
    target = get_credential_target(provider)
    try:
        keyring.delete_password(target, CREDENTIAL_USERNAME)
        return True
    except PasswordDeleteError:
        return False


def has_api_key(provider: str) -> bool:
    """Return True if a non-empty credential exists for the given provider."""
    return get_api_key(provider) is not None


def mask_secret(secret: str) -> str:
    """Return a masked representation preserving at most the last 4 characters."""
    if not secret:
        return ""
    if len(secret) <= 4:
        return "•" * len(secret)
    return ("•" * 22) + secret[-4:]


def get_masked_key(provider: str) -> Optional[str]:
    """Return a masked representation of a stored key without exposing plaintext."""
    secret = get_api_key(provider)
    if secret is None:
        return None
    try:
        return mask_secret(secret)
    finally:
        del secret
