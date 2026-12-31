"""Ed25519 offline manifest verification, Zip-Slip protection, and storage upgrade math."""

import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
from typing import Any, Dict, List, Optional
import zipfile

from cryptography.hazmat.primitives.asymmetric import ed25519
import httpx
from pydantic import BaseModel

from backend.db import get_app_data_dir
from backend.hardware import GIB_BYTES, HardwareInfo, query_disk_space

PUBLIC_KEY_B64 = "mbhGfkgVtTnWFo36oCmAfysUP8B49RQ+n5rXw2xbnhI="
MANIFEST_URL = "https://raw.githubusercontent.com/Akshit-yadav-01/FixAI/main/config/offline_manifest.json"
SIGNATURE_URL = "https://raw.githubusercontent.com/Akshit-yadav-01/FixAI/main/config/offline_manifest.json.sig"
FETCH_TIMEOUT_SECONDS = 8.0
DEFAULT_DOWNLOAD_BUFFER_BYTES = 512 * 1024 * 1024  # 512 MiB staging buffer

NETWORK_RETRY_GUIDANCE = (
    "No internet connection detected. Please connect to the internet to set up AI engine "
    "(tip: if Wi-Fi is not working on this PC, you can use USB or Bluetooth tethering from your mobile phone)."
)


class ManifestVerificationError(RuntimeError):
    """Raised when an offline manifest fails Ed25519 signature validation."""


class ZipSlipError(ValueError):
    """Raised when a zip archive attempts directory traversal outside destination."""


class StorageUpgradePlan(BaseModel):
    """Disk space calculation for offline GGUF model upgrades."""

    new_model_size_bytes: int
    current_model_size_bytes: int
    download_buffer_bytes: int
    net_storage_difference_bytes: int
    peak_staging_storage_required_bytes: int
    net_difference_label: str
    has_sufficient_space: Optional[bool] = None


def verify_offline_manifest(
    manifest_bytes: bytes,
    signature_bytes: bytes,
    public_key_b64: str = PUBLIC_KEY_B64,
) -> bool:
    """Validate offline_manifest.json bytes against an Ed25519 signature."""
    try:
        pub_raw = base64.b64decode(public_key_b64.strip())
        public_key = ed25519.Ed25519PublicKey.from_public_bytes(pub_raw)

        sig_to_verify = signature_bytes
        if len(signature_bytes) != 64:
            # Support base64-encoded signature files if not raw 64-byte binary
            try:
                decoded = base64.b64decode(signature_bytes.strip(), validate=True)
                if len(decoded) == 64:
                    sig_to_verify = decoded
            except Exception:
                pass

        public_key.verify(sig_to_verify, manifest_bytes)
        return True
    except Exception:
        return False


def compute_file_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute lowercase hexadecimal SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with Path(file_path).open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def verify_file_sha256(file_path: Path, expected_sha256: str) -> bool:
    """Verify a file's SHA-256 digest matches expected_sha256 (case-insensitive)."""
    cleaned = expected_sha256.strip().lower()
    if not cleaned or cleaned.startswith("<"):
        return False
    if not Path(file_path).is_file():
        return False
    return compute_file_sha256(file_path) == cleaned


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> List[Path]:
    """Extract a zip archive while strictly preventing Zip-Slip path traversal."""
    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    extracted: List[Path] = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        # Validate all archive members before extracting anything
        resolved_targets: List[tuple[zipfile.ZipInfo, Path]] = []
        for info in zf.infolist():
            member_path = (dest_root / info.filename).resolve()
            if member_path != dest_root and dest_root not in member_path.parents:
                raise ZipSlipError(f"Blocked Zip-Slip path traversal entry: {info.filename}")
            resolved_targets.append((info, member_path))

        for info, target_path in resolved_targets:
            if info.is_dir():
                target_path.mkdir(parents=True, exist_ok=True)
                continue
            target_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target_path.open("wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
            extracted.append(target_path)

    return extracted


def calculate_upgrade_storage(
    new_model_size_bytes: int,
    current_model_size_bytes: int = 0,
    download_buffer_bytes: int = DEFAULT_DOWNLOAD_BUFFER_BYTES,
    free_disk_bytes: Optional[int] = None,
) -> StorageUpgradePlan:
    """Calculate net storage difference and peak staging disk requirement for model upgrades."""
    net_diff = int(new_model_size_bytes) - int(current_model_size_bytes)
    peak_required = int(new_model_size_bytes) + int(download_buffer_bytes)
    abs_gb = abs(net_diff) / GIB_BYTES
    label = f"+{abs_gb:.1f} GB required" if net_diff >= 0 else f"-{abs_gb:.1f} GB freed"
    sufficient = (free_disk_bytes > peak_required) if free_disk_bytes is not None else None

    return StorageUpgradePlan(
        new_model_size_bytes=int(new_model_size_bytes),
        current_model_size_bytes=int(current_model_size_bytes),
        download_buffer_bytes=int(download_buffer_bytes),
        net_storage_difference_bytes=net_diff,
        peak_staging_storage_required_bytes=peak_required,
        net_difference_label=label,
        has_sufficient_space=sufficient,
    )


def get_default_manifest_cache_dir() -> Path:
    """Return %LOCALAPPDATA%\\FixAI\\manifests."""
    return get_app_data_dir() / "manifests"


def get_default_offline_fallback_path() -> Path:
    """Return iteration_2/config/offline_manifest.fallback.json."""
    return Path(__file__).resolve().parent.parent / "config" / "offline_manifest.fallback.json"


def get_default_offline_fallback_sig_path() -> Path:
    """Return iteration_2/config/offline_manifest.fallback.json.sig."""
    return Path(__file__).resolve().parent.parent / "config" / "offline_manifest.fallback.json.sig"


@dataclass(frozen=True)
class ManifestLoadResult:
    """Loaded offline manifest coupled with verification status and source."""

    manifest: Dict[str, Any]
    source: str  # "remote" | "cache" | "fallback"
    verified: bool
    guidance: Optional[str] = None


class OfflineManifestManager:
    """Fetches, Ed25519-verifies, and caches offline_manifest.json."""

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        fallback_path: Optional[Path] = None,
        manifest_url: str = MANIFEST_URL,
        signature_url: str = SIGNATURE_URL,
        public_key_b64: str = PUBLIC_KEY_B64,
        timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
    ) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else get_default_manifest_cache_dir()
        self.fallback_path = (
            Path(fallback_path) if fallback_path is not None else get_default_offline_fallback_path()
        )
        self.manifest_url = manifest_url
        self.signature_url = signature_url
        self.public_key_b64 = public_key_b64
        self.timeout_seconds = timeout_seconds

    @property
    def cached_manifest_path(self) -> Path:
        return self.cache_dir / "offline_manifest.json"

    @property
    def cached_signature_path(self) -> Path:
        return self.cache_dir / "offline_manifest.json.sig"

    def _write_verified_cache(self, manifest_bytes: bytes, signature_bytes: bytes) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_manifest = self.cached_manifest_path.with_suffix(".json.tmp")
        tmp_sig = self.cached_signature_path.with_suffix(".sig.tmp")
        tmp_manifest.write_bytes(manifest_bytes)
        tmp_sig.write_bytes(signature_bytes)
        os.replace(tmp_manifest, self.cached_manifest_path)
        os.replace(tmp_sig, self.cached_signature_path)

    def load_verified_cache(self) -> Optional[Dict[str, Any]]:
        """Load cached offline_manifest.json only if its cached .sig verifies via Ed25519."""
        if not self.cached_manifest_path.is_file() or not self.cached_signature_path.is_file():
            return None
        try:
            manifest_bytes = self.cached_manifest_path.read_bytes()
            signature_bytes = self.cached_signature_path.read_bytes()
            if not verify_offline_manifest(manifest_bytes, signature_bytes, self.public_key_b64):
                return None
            data = json.loads(manifest_bytes.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def load_fallback(self) -> Dict[str, Any]:
        """Load bundled iteration_2/config/offline_manifest.fallback.json."""
        data = json.loads(self.fallback_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid offline manifest fallback in {self.fallback_path}")
        return data

    def load_verified_fallback(self) -> tuple[Dict[str, Any], bool]:
        """Load bundled fallback manifest and verify its bundled .sig against Ed25519 key."""
        manifest_bytes = self.fallback_path.read_bytes()
        data = json.loads(manifest_bytes.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid offline manifest fallback in {self.fallback_path}")
        sig_path = self.fallback_path.with_suffix(".json.sig")
        if sig_path.is_file():
            sig_bytes = sig_path.read_bytes()
            if verify_offline_manifest(manifest_bytes, sig_bytes, self.public_key_b64):
                return (data, True)
        return (data, False)

    def fetch_and_verify(self) -> ManifestLoadResult:
        """Fetch remote manifest & signature over HTTPS, verify Ed25519 before caching, else fallback."""
        try:
            if not self.manifest_url.lower().startswith("https://") or not self.signature_url.lower().startswith("https://"):
                raise ManifestVerificationError("Remote manifest and signature URLs must use https://.")
            with httpx.Client(timeout=self.timeout_seconds, follow_redirects=False) as client:
                m_resp = client.get(self.manifest_url)
                m_resp.raise_for_status()
                s_resp = client.get(self.signature_url)
                s_resp.raise_for_status()
                if len(m_resp.content) > 5 * 1024 * 1024 or len(s_resp.content) > 4096:
                    raise ManifestVerificationError("Remote manifest or signature exceeds size cap.")
                manifest_bytes = m_resp.content
                signature_bytes = s_resp.content

            if not verify_offline_manifest(manifest_bytes, signature_bytes, self.public_key_b64):
                raise ManifestVerificationError("Ed25519 signature verification failed for remote manifest.")

            parsed = json.loads(manifest_bytes.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ManifestVerificationError("Remote offline manifest is not a JSON object.")

            self._write_verified_cache(manifest_bytes, signature_bytes)
            return ManifestLoadResult(manifest=parsed, source="remote", verified=True)
        except ManifestVerificationError:
            raise
        except Exception:
            cached = self.load_verified_cache()
            if cached is not None:
                return ManifestLoadResult(manifest=cached, source="cache", verified=True)
            fallback_data, fallback_verified = self.load_verified_fallback()
            return ManifestLoadResult(
                manifest=fallback_data,
                source="fallback",
                verified=fallback_verified,
                guidance=NETWORK_RETRY_GUIDANCE,
            )

    async def afetch_and_verify(self) -> ManifestLoadResult:
        """Async fetch remote manifest & signature, verify Ed25519 before caching."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                m_resp = await client.get(self.manifest_url)
                m_resp.raise_for_status()
                s_resp = await client.get(self.signature_url)
                s_resp.raise_for_status()
                manifest_bytes = m_resp.content
                signature_bytes = s_resp.content

            if not verify_offline_manifest(manifest_bytes, signature_bytes, self.public_key_b64):
                raise ManifestVerificationError("Ed25519 signature verification failed for remote manifest.")

            parsed = json.loads(manifest_bytes.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ManifestVerificationError("Remote offline manifest is not a JSON object.")

            self._write_verified_cache(manifest_bytes, signature_bytes)
            return ManifestLoadResult(manifest=parsed, source="remote", verified=True)
        except ManifestVerificationError:
            raise
        except Exception:
            cached = self.load_verified_cache()
            if cached is not None:
                return ManifestLoadResult(manifest=cached, source="cache", verified=True)
            fallback_data, fallback_verified = self.load_verified_fallback()
            return ManifestLoadResult(
                manifest=fallback_data,
                source="fallback",
                verified=fallback_verified,
                guidance=NETWORK_RETRY_GUIDANCE,
            )

    @staticmethod
    def _normalize_tier_entry(tier_name: str, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Ensure normalized `quant`, `min_ram_gb`, and `context` fields are populated."""
        normalized = dict(entry)
        if "context" not in normalized:
            ctx = 8192
            args = normalized.get("server_args") or []
            for idx, arg in enumerate(args):
                if str(arg) == "-c" and idx + 1 < len(args):
                    try:
                        ctx = int(args[idx + 1])
                    except (TypeError, ValueError):
                        pass
                    break
            normalized["context"] = ctx
        if "min_ram_gb" not in normalized:
            if tier_name in ("vram_32gb",):
                normalized["min_ram_gb"] = 64
            elif tier_name in ("vram_16gb", "vram_24gb"):
                normalized["min_ram_gb"] = 32
            else:
                normalized["min_ram_gb"] = 16
        if "quant" not in normalized:
            urls = normalized.get("urls") or []
            quant = ""
            if urls:
                fname = str(urls[0]).rsplit("/", 1)[-1]
                for marker in ("Q2_K_XL", "Q3_K_M", "Q4_K_M", "Q4_K_XL", "Q5_K_M", "Q6_K_XL", "Q6_K", "Q8_0", "IQ3_S"):
                    if marker in fname:
                        quant = marker
                        break
            normalized["quant"] = quant or "GGUF"
        return normalized

    def get_tier(self, manifest: Dict[str, Any], tier_name: str) -> Optional[Dict[str, Any]]:
        """Retrieve a normalized model tier descriptor by name (e.g. 'vram_4gb')."""
        tiers = manifest.get("tiers") or {}
        entry = tiers.get(tier_name)
        return self._normalize_tier_entry(tier_name, entry) if isinstance(entry, dict) else None

    def select_tier_for_hardware(
        self,
        manifest: Dict[str, Any],
        hw_info: HardwareInfo,
    ) -> Optional[Dict[str, Any]]:
        """Return the recommended offline model tier entry for HardwareInfo, or None if ineligible."""
        if not hw_info.builtin_offline_eligible or not hw_info.recommended_offline_tier:
            return None
        tier_data = self.get_tier(manifest, hw_info.recommended_offline_tier)
        if tier_data is None:
            return None
        return {"tier_id": hw_info.recommended_offline_tier, **tier_data}

    def get_runtime_asset(
        self,
        manifest: Dict[str, Any],
        backend: str,
    ) -> Optional[Dict[str, Any]]:
        """Return llama.cpp runtime asset metadata for 'cuda13', 'cuda12', 'vulkan', or 'cpu'."""
        llama_meta = manifest.get("llama.cpp") or {}
        assets = llama_meta.get("assets") or {}
        entry = assets.get(backend)
        return entry if isinstance(entry, dict) else None


ProgressCallback = Callable[[Dict[str, Any]], Awaitable[None] | None]


async def _emit_progress(cb: Optional[ProgressCallback], payload: Dict[str, Any]) -> None:
    if cb is None:
        return
    import asyncio

    res = cb(payload)
    if asyncio.iscoroutine(res):
        await res


async def download_and_verify_file(
    urls: List[str],
    dest_path: Path,
    expected_sha256: str,
    *,
    expected_size_bytes: Optional[int] = None,
    staging_dir: Optional[Path] = None,
    stage_label: str = "downloading",
    progress_cb: Optional[ProgressCallback] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> Path:
    """Stream-download a file into staging, verify size & SHA-256, and promote atomically."""
    dest = Path(dest_path)
    if dest.is_file() and verify_file_sha256(dest, expected_sha256):
        if expected_size_bytes is None or dest.stat().st_size == expected_size_bytes:
            await _emit_progress(
                progress_cb,
                {
                    "stage": stage_label,
                    "bytes_downloaded": dest.stat().st_size,
                    "total_bytes": dest.stat().st_size,
                    "percent": 100.0,
                    "cached": True,
                },
            )
            return dest

    stage_root = Path(staging_dir) if staging_dir is not None else (get_app_data_dir() / "staging")
    stage_root.mkdir(parents=True, exist_ok=True)
    part_path = stage_root / f"{dest.name}.part"
    dest.parent.mkdir(parents=True, exist_ok=True)

    last_error: Optional[Exception] = None
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0))
    try:
        for url in urls:
            try:
                if not str(url).lower().startswith("https://"):
                    raise ValueError(f"Download URL must use https://: {url}")
                downloaded = 0
                with part_path.open("wb") as fh:
                    async with client.stream("GET", url) as resp:
                        resp.raise_for_status()
                        header_len = resp.headers.get("Content-Length")
                        total = int(header_len) if header_len and header_len.isdigit() else (expected_size_bytes or 0)
                        async for chunk in resp.aiter_bytes(chunk_size=262144):
                            fh.write(chunk)
                            downloaded += len(chunk)
                            pct = round((downloaded / total) * 100.0, 1) if total > 0 else 0.0
                            await _emit_progress(
                                progress_cb,
                                {
                                    "stage": stage_label,
                                    "bytes_downloaded": downloaded,
                                    "total_bytes": total,
                                    "percent": min(pct, 100.0),
                                    "url": url,
                                },
                            )

                if expected_size_bytes is not None and part_path.stat().st_size != expected_size_bytes:
                    raise ValueError(
                        f"Downloaded size mismatch for {dest.name}: "
                        f"expected {expected_size_bytes}, got {part_path.stat().st_size}"
                    )
                if not verify_file_sha256(part_path, expected_sha256):
                    raise ManifestVerificationError(f"SHA-256 verification failed for {dest.name}")

                os.replace(part_path, dest)
                return dest
            except Exception as exc:
                last_error = exc
                if part_path.exists():
                    try:
                        part_path.unlink()
                    except OSError:
                        pass
                if isinstance(exc, ManifestVerificationError):
                    raise
    finally:
        if owns_client:
            await client.aclose()

    raise RuntimeError(f"Failed to download {dest.name}: {last_error}")


def _flatten_extracted_runtime(extract_dir: Path, runtime_dir: Path) -> None:
    """Copy extracted llama-server.exe and runtime DLLs into runtime_dir cleanly."""
    runtime_dir.mkdir(parents=True, exist_ok=True)
    for item in Path(extract_dir).rglob("*"):
        if item.is_file():
            target = runtime_dir / item.name
            shutil.copy2(item, target)


async def download_offline_assets(
    manifest: Dict[str, Any],
    tier_id: str,
    backend: str,
    *,
    runtime_dir: Path,
    models_dir: Path,
    staging_dir: Optional[Path] = None,
    fallback_backend: Optional[str] = None,
    progress_cb: Optional[ProgressCallback] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Download, Zip-Slip validate, and SHA-256 verify llama.cpp runtimes + GGUF model."""
    mgr = OfflineManifestManager()
    tier = mgr.get_tier(manifest, tier_id)
    if tier is None:
        raise ValueError(f"Unknown offline tier '{tier_id}'.")

    # Stage preferred backend AND fallback backends (e.g. CUDA -> Vulkan -> CPU) so fallback ladder works offline
    backends_to_stage: List[str] = []
    for candidate in (backend, fallback_backend, "cpu"):
        if candidate and candidate not in backends_to_stage and mgr.get_runtime_asset(manifest, candidate) is not None:
            backends_to_stage.append(candidate)
    if not backends_to_stage:
        raise ValueError(f"No llama.cpp runtime asset found for backend '{backend}'.")

    runtime_archives: List[tuple[str, str, Dict[str, Any]]] = []
    for b_name in backends_to_stage:
        runtime_asset = mgr.get_runtime_asset(manifest, b_name)
        assert runtime_asset is not None
        if "main" in runtime_asset:
            runtime_archives.append((b_name, "main", runtime_asset["main"]))
            if "cudart" in runtime_asset:
                runtime_archives.append((b_name, "cudart", runtime_asset["cudart"]))
        else:
            runtime_archives.append((b_name, b_name, runtime_asset))

    model_size = int(tier.get("size_bytes", 0))
    runtime_size = sum(int(entry.get("size", 0)) for _, _, entry in runtime_archives)
    free_bytes, _ = query_disk_space(models_dir)
    if free_bytes > 0:
        plan = calculate_upgrade_storage(
            new_model_size_bytes=model_size + runtime_size,
            free_disk_bytes=free_bytes,
        )
        if plan.has_sufficient_space is False:
            raise RuntimeError(
                f"Insufficient disk space in {models_dir}. "
                f"Need {plan.peak_staging_storage_required_bytes / GIB_BYTES:.1f} GB free."
            )

    stage_root = Path(staging_dir) if staging_dir is not None else (get_app_data_dir() / "staging")
    stage_root.mkdir(parents=True, exist_ok=True)

    # 1. Download & extract llama.cpp runtime archives (preferred + fallback)
    for b_name, part_name, meta in runtime_archives:
        if ".." in b_name or "/" in b_name or "\\" in b_name:
            raise ValueError(f"Invalid backend name '{b_name}'.")
        zip_dest = stage_root / f"llama-{b_name}-{part_name}.zip"
        await download_and_verify_file(
            [str(meta["url"])],
            zip_dest,
            str(meta["sha256"]),
            expected_size_bytes=int(meta["size"]) if meta.get("size") else None,
            staging_dir=stage_root,
            stage_label=f"runtime:{b_name}:{part_name}",
            progress_cb=progress_cb,
            http_client=http_client,
        )
        extract_tmp = stage_root / f"extract-{b_name}-{part_name}"
        if extract_tmp.exists():
            shutil.rmtree(extract_tmp, ignore_errors=True)
        safe_extract_zip(zip_dest, extract_tmp)
        _flatten_extracted_runtime(extract_tmp, Path(runtime_dir))
        shutil.rmtree(extract_tmp, ignore_errors=True)
        try:
            zip_dest.unlink()
        except OSError:
            pass

    # 2. Download & verify GGUF model
    model_dest = Path(models_dir) / "active_model.gguf"
    model_urls = [str(u) for u in (tier.get("urls") or []) if u]
    if not model_urls:
        raise ValueError(f"Tier '{tier_id}' has no download URLs.")

    await download_and_verify_file(
        model_urls,
        model_dest,
        str(tier["sha256"]),
        expected_size_bytes=model_size or None,
        staging_dir=stage_root,
        stage_label=f"model:{tier_id}",
        progress_cb=progress_cb,
        http_client=http_client,
    )

    exe_name = "llama-server.exe" if os.name == "nt" else "llama-server"
    exe_path = Path(runtime_dir) / exe_name
    return {
        "tier_id": tier_id,
        "backend": backends_to_stage[0],
        "staged_backends": backends_to_stage,
        "model": tier.get("model", tier_id),
        "model_path": str(model_dest),
        "model_sha256": str(tier["sha256"]),
        "exe_path": str(exe_path),
        "size_bytes": model_size,
    }
