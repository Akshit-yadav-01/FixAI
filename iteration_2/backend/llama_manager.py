"""Managed llama.cpp (`llama-server.exe`) supervisor and GPU-to-CPU fallback ladder."""

import asyncio
from collections.abc import Awaitable, Callable
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from typing import Any, Dict, List, Optional

import httpx
from pydantic import BaseModel, Field

from backend.db import get_app_data_dir
from backend.offline_manifest_verifier import verify_file_sha256
from backend.runner import WindowsJobObject, build_sanitized_env


def get_program_data_dir() -> Path:
    """Return %ProgramData%\\FixAI."""
    return Path(os.environ.get("ProgramData", "C:\\ProgramData")) / "FixAI"


def get_default_runtime_dir() -> Path:
    """Return %ProgramData%\\FixAI\\runtime."""
    return get_program_data_dir() / "runtime"


def get_default_models_dir() -> Path:
    """Return %LOCALAPPDATA%\\FixAI\\models."""
    return get_app_data_dir() / "models"


def get_default_staging_dir() -> Path:
    """Return %LOCALAPPDATA%\\FixAI\\staging."""
    return get_app_data_dir() / "staging"


class LlamaLaunchAttempt(BaseModel):
    """Single attempt along the automatic GPU -> reduced offload -> CPU -> small tier ladder."""

    tier_name: str
    backend: str
    model_path: str
    ngl: int
    context_size: int
    succeeded: bool = False
    error: Optional[str] = None


class LlamaLaunchResult(BaseModel):
    """Outcome of starting llama-server.exe across the fallback ladder."""

    ok: bool
    port: Optional[int] = None
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    active_backend: Optional[str] = None
    active_model_path: Optional[str] = None
    attempts: List[LlamaLaunchAttempt] = Field(default_factory=list)
    ui_actions: List[str] = Field(default_factory=list)
    error: Optional[str] = None


def find_free_port(host: str = "127.0.0.1") -> int:
    """Bind an ephemeral socket on loopback to allocate a free port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def generate_local_api_key() -> str:
    """Generate a cryptographically random bearer token for local llama-server auth."""
    return secrets.token_urlsafe(32)


def _is_real_sha256(expected_sha256: Optional[str]) -> bool:
    return bool(
        expected_sha256
        and expected_sha256.strip()
        and not expected_sha256.strip().startswith("<")
    )


class LlamaManager:
    """Supervises llama-server.exe with loopback-only binding, SHA-256 verification, and fallback."""

    def __init__(
        self,
        runtime_dir: Optional[Path] = None,
        models_dir: Optional[Path] = None,
        staging_dir: Optional[Path] = None,
        process_launcher: Optional[Callable[[List[str]], Any]] = None,
        health_checker: Optional[Callable[[str, str], Awaitable[bool] | bool]] = None,
    ) -> None:
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else get_default_runtime_dir()
        self.models_dir = Path(models_dir) if models_dir is not None else get_default_models_dir()
        self.staging_dir = Path(staging_dir) if staging_dir is not None else get_default_staging_dir()
        self._process_launcher = process_launcher
        self._health_checker = health_checker

        self.process: Any = None
        self.job_object: Optional[WindowsJobObject] = None
        self.port: Optional[int] = None
        self.api_key: Optional[str] = None
        self.active_model_path: Optional[Path] = None

    def get_server_executable(self) -> Path:
        """Return path to llama-server binary in runtime_dir."""
        name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
        return self.runtime_dir / name

    def build_launch_command(
        self,
        exe_path: Path,
        model_path: Path,
        port: int,
        api_key: str,
        *,
        ngl: int = 99,
        context_size: int = 8192,
        extra_server_args: Optional[List[str]] = None,
    ) -> List[str]:
        """Build CLI invocation for llama-server.exe bound strictly to 127.0.0.1."""
        cmd = [
            str(exe_path),
            "-m",
            str(model_path),
            "-ngl",
            str(ngl),
            "-c",
            str(context_size),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--api-key",
            api_key,
        ]
        if extra_server_args:
            skip_next = False
            for idx, arg in enumerate(extra_server_args):
                if skip_next:
                    skip_next = False
                    continue
                token = str(arg)
                if token in ("-c", "--ctx-size", "-ngl", "--host", "--port", "--api-key", "-m", "-b", "--bind"):
                    skip_next = idx + 1 < len(extra_server_args)
                    continue
                if token.startswith(("-c=", "--ctx-size=", "-ngl=", "--host=", "--port=", "--api-key=", "-m=", "-b=", "--bind=")):
                    continue
                cmd.append(token)
        return cmd

    def verify_artifacts(
        self,
        exe_path: Path,
        model_path: Path,
        *,
        expected_exe_sha256: Optional[str] = None,
        expected_model_sha256: Optional[str] = None,
    ) -> None:
        """Verify runtime binary and GGUF model existence and SHA-256 hashes before launch."""
        if not exe_path.is_file():
            raise FileNotFoundError(f"llama-server executable not found: {exe_path}")
        if not model_path.is_file():
            raise FileNotFoundError(f"GGUF model file not found: {model_path}")
        if _is_real_sha256(expected_exe_sha256) and not verify_file_sha256(
            exe_path, str(expected_exe_sha256)
        ):
            raise ValueError(f"SHA-256 verification failed for {exe_path}")
        if _is_real_sha256(expected_model_sha256) and not verify_file_sha256(
            model_path, str(expected_model_sha256)
        ):
            raise ValueError(f"SHA-256 verification failed for {model_path}")

    def build_fallback_ladder(
        self,
        preferred_backend: str,
        model_path: Path,
        *,
        fallback_model_path: Optional[Path] = None,
        context_size: int = 8192,
    ) -> List[Dict[str, Any]]:
        """Construct the 4-tier GPU -> reduced offload -> CPU -> smaller tier ladder."""
        ladder: List[Dict[str, Any]] = []
        if preferred_backend != "cpu":
            ladder.append(
                {
                    "tier_name": "preferred_gpu",
                    "backend": preferred_backend,
                    "model_path": Path(model_path),
                    "ngl": 99,
                    "context_size": context_size,
                }
            )
            ladder.append(
                {
                    "tier_name": "reduced_gpu_offload",
                    "backend": preferred_backend,
                    "model_path": Path(model_path),
                    "ngl": 20,
                    "context_size": min(context_size, 4096),
                }
            )
        ladder.append(
            {
                "tier_name": "cpu_fallback",
                "backend": "cpu",
                "model_path": Path(model_path),
                "ngl": 0,
                "context_size": min(context_size, 4096),
            }
        )
        if fallback_model_path is not None and Path(fallback_model_path) != Path(model_path):
            ladder.append(
                {
                    "tier_name": "smaller_model_tier",
                    "backend": "cpu",
                    "model_path": Path(fallback_model_path),
                    "ngl": 0,
                    "context_size": min(context_size, 4096),
                }
            )
        return ladder

    async def _wait_until_ready(
        self,
        port: int,
        api_key: str,
        timeout_seconds: float = 20.0,
    ) -> bool:
        """Poll local llama-server /health endpoint until ready or process exits."""
        base_url = f"http://127.0.0.1:{port}"
        if self._health_checker is not None:
            res = self._health_checker(base_url, api_key)
            if asyncio.iscoroutine(res):
                res = await res
            return bool(res)

        deadline = asyncio.get_running_loop().time() + timeout_seconds
        headers = {"Authorization": f"Bearer {api_key}"}
        async with httpx.AsyncClient(timeout=2.0) as client:
            while asyncio.get_running_loop().time() < deadline:
                if self.process is not None and self.process.poll() is not None:
                    return False
                try:
                    resp = await client.get(f"{base_url}/health", headers=headers)
                    if resp.status_code == 200:
                        return True
                except Exception:
                    pass
                await asyncio.sleep(0.25)
        return False

    def _spawn_process(self, cmd: List[str]) -> Any:
        if self._process_launcher is not None:
            return self._process_launcher(cmd)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=build_sanitized_env(),
            creationflags=creationflags,
            start_new_session=(sys.platform != "win32"),
        )
        job = WindowsJobObject()
        if getattr(proc, "pid", None):
            job.assign_pid(proc.pid)
        self.job_object = job
        return proc

    def stop(self) -> None:
        """Terminate any active llama-server process and release its Job Object."""
        if self.job_object is not None:
            try:
                self.job_object.terminate(exit_code=0)
            except Exception:
                pass
            self.job_object.close()
            self.job_object = None

        if self.process is not None:
            try:
                if hasattr(self.process, "poll") and self.process.poll() is None:
                    self.process.terminate()
            except Exception:
                pass
            self.process = None

        self.port = None
        self.api_key = None

    def is_running(self) -> bool:
        """Return True if a managed llama-server process is currently alive."""
        if self.process is None:
            return False
        if hasattr(self.process, "poll"):
            return self.process.poll() is None
        return True

    async def start_with_fallback(
        self,
        model_path: Path,
        *,
        preferred_backend: str = "cpu",
        fallback_model_path: Optional[Path] = None,
        exe_path: Optional[Path] = None,
        expected_exe_sha256: Optional[str] = None,
        expected_model_sha256: Optional[str] = None,
        context_size: int = 8192,
        extra_server_args: Optional[List[str]] = None,
        ready_timeout_seconds: float = 20.0,
    ) -> LlamaLaunchResult:
        """Launch llama-server.exe walking the automatic GPU -> CPU -> smaller tier ladder."""
        self.stop()
        resolved_exe = Path(exe_path) if exe_path is not None else self.get_server_executable()
        ladder = self.build_fallback_ladder(
            preferred_backend=preferred_backend,
            model_path=Path(model_path),
            fallback_model_path=fallback_model_path,
            context_size=context_size,
        )
        attempts: List[LlamaLaunchAttempt] = []

        for step in ladder:
            step_model = Path(step["model_path"])
            attempt = LlamaLaunchAttempt(
                tier_name=step["tier_name"],
                backend=step["backend"],
                model_path=str(step_model),
                ngl=int(step["ngl"]),
                context_size=int(step["context_size"]),
            )
            try:
                # Verify SHA-256 only against primary model if expected_model_sha256 corresponds to it
                model_hash = expected_model_sha256 if step_model == Path(model_path) else None
                self.verify_artifacts(
                    resolved_exe,
                    step_model,
                    expected_exe_sha256=expected_exe_sha256,
                    expected_model_sha256=model_hash,
                )
                port = find_free_port("127.0.0.1")
                api_key = generate_local_api_key()
                cmd = self.build_launch_command(
                    resolved_exe,
                    step_model,
                    port,
                    api_key,
                    ngl=attempt.ngl,
                    context_size=attempt.context_size,
                    extra_server_args=extra_server_args,
                )
                self.process = self._spawn_process(cmd)
                self.port = port
                self.api_key = api_key

                if await self._wait_until_ready(port, api_key, timeout_seconds=ready_timeout_seconds):
                    attempt.succeeded = True
                    attempts.append(attempt)
                    self.active_model_path = step_model
                    return LlamaLaunchResult(
                        ok=True,
                        port=port,
                        api_key=api_key,
                        base_url=f"http://127.0.0.1:{port}/v1",
                        active_backend=attempt.backend,
                        active_model_path=str(step_model),
                        attempts=attempts,
                    )

                attempt.error = "llama-server failed readiness check"
                self.stop()
            except Exception as exc:
                attempt.error = str(exc)
                self.stop()

            attempts.append(attempt)

        return LlamaLaunchResult(
            ok=False,
            attempts=attempts,
            ui_actions=["Retry with CPU", "Open AI Settings"],
            error="All llama.cpp launch fallback tiers failed.",
        )

    async def safe_replace_model(
        self,
        staged_model_path: Path,
        active_model_path: Path,
        *,
        expected_sha256: str,
        expected_size_bytes: int,
        smoke_test_fn: Callable[[Path], Awaitable[bool] | bool],
        preferred_backend: str = "cpu",
        exe_path: Optional[Path] = None,
    ) -> LlamaLaunchResult:
        """Verify staged model, smoke test, restart llama-server, and delete superseded file."""
        staged = Path(staged_model_path)
        active = Path(active_model_path)

        if not staged.is_file():
            raise FileNotFoundError(f"Staged model not found: {staged}")
        if staged.stat().st_size != expected_size_bytes:
            raise ValueError(
                f"Staged model size mismatch: expected {expected_size_bytes}, got {staged.stat().st_size}"
            )
        if not verify_file_sha256(staged, expected_sha256):
            raise ValueError("Staged model failed SHA-256 verification.")

        smoke_ok = smoke_test_fn(staged)
        if asyncio.iscoroutine(smoke_ok):
            smoke_ok = await smoke_ok
        if not smoke_ok:
            raise RuntimeError("Staged model failed 1-token smoke test; keeping current active model.")

        # Preserve old model backup path until new server starts cleanly
        superseded_backup: Optional[Path] = None
        if active.is_file() and active.resolve() != staged.resolve():
            superseded_backup = active.with_suffix(active.suffix + ".old")
            if superseded_backup.exists():
                superseded_backup.unlink()
            self.stop()
            os.replace(active, superseded_backup)
        else:
            self.stop()

        active.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, active)

        launch_res = await self.start_with_fallback(
            active,
            preferred_backend=preferred_backend,
            exe_path=exe_path,
            expected_model_sha256=expected_sha256,
        )
        if launch_res.ok:
            if superseded_backup is not None and superseded_backup.is_file():
                try:
                    superseded_backup.unlink()
                except OSError:
                    pass
            return launch_res

        # Roll back to previous model if new launch failed
        if superseded_backup is not None and superseded_backup.is_file():
            os.replace(superseded_backup, active)
            await self.start_with_fallback(active, preferred_backend=preferred_backend, exe_path=exe_path)
        return launch_res
