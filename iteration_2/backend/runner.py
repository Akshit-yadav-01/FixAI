"""Asynchronous graph runner, 10-minute phase watchdog, Windows Job Objects, and reboot handshake."""

import asyncio
from collections.abc import Awaitable, Callable
import ctypes
from ctypes import Structure, byref, c_int32, c_size_t, c_uint32, c_uint64, c_void_p, c_wchar_p
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from backend.db import DatabaseManager, get_app_data_dir, is_safe_thread_id
from backend.guardrails import assert_script_safe
from backend.state import ConversationDelta, delta_to_state_patch

DEFAULT_PHASE_TIMEOUT_SECONDS = 600  # 10-minute per-phase resetting watchdog
REBOOT_TASK_NAME = "FixAI_RebootResume"
TRANSIENT_LOCK_BACKOFF_SECONDS: Tuple[int, ...] = (1, 2, 4, 8, 16)

PS_TRANSIENT_LOCK_HELPER = """
function Invoke-WithLockRetry {
    param(
        [Parameter(Mandatory=$true)][scriptblock]$Action
    )
    $delays = @(1, 2, 4, 8, 16)
    for ($attempt = 0; $attempt -le $delays.Count; $attempt++) {
        try {
            return (& $Action)
        } catch {
            $msg = $_.Exception.Message
            $isLock = ($msg -match 'being used by another process|sharing violation|cannot access the file|StopPending|StartPending|locked|in use')
            if ($isLock -and $attempt -lt $delays.Count) {
                Start-Sleep -Seconds $delays[$attempt]
                continue
            }
            throw
        }
    }
}
""".strip()

TRANSIENT_LOCK_ERROR_RE = re.compile(
    r"(?i)(being used by another process|sharing violation|error_sharing_violation|"
    r"cannot access the file|lock timeout|stoppending|startpending|registry key.*marked for deletion)"
)

SENSITIVE_ENV_EXACT = {
    "LANGCHAIN_API_KEY",
    "LANGCHAIN_TRACING_V2",
    "LANGCHAIN_PROJECT",
    "LANGSMITH_API_KEY",
    "TAVILY_API_KEY",
    "OPENAI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GROQ_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "MISTRAL_API_KEY",
}
SENSITIVE_ENV_PREFIXES = ("LANGCHAIN_", "LANGSMITH_")
SENSITIVE_ENV_SUBSTRINGS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD")

SECRET_REDACTION_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"tvly-[A-Za-z0-9_-]{12,}"),
    re.compile(r"gsk_[A-Za-z0-9_-]{12,}"),
    re.compile(r"nvapi-[A-Za-z0-9_-]{12,}"),
    re.compile(r"lsv2_[A-Za-z0-9_-]{12,}"),
    re.compile(r"(?i)(x-goog-api-key['\":\s=]+)[A-Za-z0-9._-]{8,}"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._-]{8,}"),
]


def escape_ps_single_quoted(raw: str) -> str:
    """Escape ASCII and Unicode PowerShell curly single-quote delimiters."""
    return (
        raw.replace("'", "''")
        .replace("\u2018", "''")
        .replace("\u2019", "''")
        .replace("\u201a", "''")
        .replace("\u201b", "''")
    )


class PhaseResult(BaseModel):
    """Structured outcome of executing a single PowerShell diagnostic/repair phase."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    classification: str = "success"  # "success" | "retryable" | "fatal" | "reboot_requested"
    fatal: bool = False
    retryable: bool = False
    reboot_requested: bool = False
    timed_out: bool = False
    reason: str = ""
    phase_index: int = 1
    duration_seconds: float = 0.0


def build_sanitized_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return a copy of the environment with LangChain/LangSmith and API secrets stripped."""
    source = base_env if base_env is not None else os.environ
    sanitized: Dict[str, str] = {}
    for key, value in source.items():
        upper_key = key.upper()
        if upper_key in SENSITIVE_ENV_EXACT:
            continue
        if upper_key.startswith(SENSITIVE_ENV_PREFIXES):
            continue
        if any(marker in upper_key for marker in SENSITIVE_ENV_SUBSTRINGS):
            continue
        sanitized[key] = value
    return sanitized


def redact_secrets(text: str, extra_secrets: Optional[List[str]] = None) -> str:
    """Redact API keys and bearer tokens in memory before writing logs to disk."""
    if not text:
        return ""
    redacted = text
    for secret in extra_secrets or []:
        if secret and len(secret) >= 4:
            redacted = redacted.replace(secret, "[REDACTED]")
    for pattern in SECRET_REDACTION_PATTERNS:
        if pattern.groups:
            redacted = pattern.sub(r"\1[REDACTED]", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def classify_exit_code(
    exit_code: int,
    *,
    timed_out: bool = False,
    current_phase: int = 1,
    total_phases: int = 1,
) -> str:
    """Classify a PowerShell exit code according to the FixAI execution contract."""
    if timed_out or exit_code == 99 or exit_code < 0 or exit_code > 100:
        return "fatal"
    if exit_code == 0:
        return "success"
    if exit_code == 100:
        return "reboot_requested" if current_phase < total_phases else "success"
    if 1 <= exit_code <= 98:
        return "retryable"
    return "fatal"


# ---------------------------------------------------------------------------
# Windows Job Object Process Isolation (JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
# ---------------------------------------------------------------------------

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001


class _IO_COUNTERS(Structure):
    _fields_ = [
        ("ReadOperationCount", c_uint64),
        ("WriteOperationCount", c_uint64),
        ("OtherOperationCount", c_uint64),
        ("ReadTransferCount", c_uint64),
        ("WriteTransferCount", c_uint64),
        ("OtherTransferCount", c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", c_uint32),
        ("MinimumWorkingSetSize", c_size_t),
        ("MaximumWorkingSetSize", c_size_t),
        ("ActiveProcessLimit", c_uint32),
        ("Affinity", c_size_t),
        ("PriorityClass", c_uint32),
        ("SchedulingClass", c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", c_size_t),
        ("JobMemoryLimit", c_size_t),
        ("PeakProcessMemoryUsed", c_size_t),
        ("PeakJobMemoryUsed", c_size_t),
    ]


class WindowsJobObject:
    """Wraps a Win32 Job Object configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""

    def __init__(self) -> None:
        self.handle: Optional[int] = None
        self.assigned: bool = False
        if sys.platform != "win32":
            return

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.restype = c_void_p
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            c_void_p(job),
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            kernel32.CloseHandle(c_void_p(job))
            return
        self.handle = int(job)

    def assign_pid(self, pid: int) -> bool:
        """Assign an OS process PID to this Job Object."""
        if sys.platform != "win32" or self.handle is None or pid <= 0:
            return False
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = c_void_p
        proc_handle = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
        if not proc_handle:
            return False
        try:
            ok = bool(kernel32.AssignProcessToJobObject(c_void_p(self.handle), c_void_p(proc_handle)))
            if ok:
                self.assigned = True
            return ok
        finally:
            kernel32.CloseHandle(c_void_p(proc_handle))

    def terminate(self, exit_code: int = 99) -> bool:
        """Terminate the entire Job Object tree (PowerShell and all spawned children)."""
        if sys.platform != "win32" or self.handle is None:
            return False
        return bool(ctypes.windll.kernel32.TerminateJobObject(c_void_p(self.handle), int(exit_code)))

    def close(self) -> None:
        """Close the Job Object handle."""
        if sys.platform == "win32" and self.handle is not None:
            ctypes.windll.kernel32.CloseHandle(c_void_p(self.handle))
            self.handle = None

    def __enter__(self) -> "WindowsJobObject":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# On-Disk State Journaling (phase.txt + redacted log.txt)
# ---------------------------------------------------------------------------


def get_session_dir(thread_id: str, base_dir: Optional[Path] = None) -> Path:
    """Return %LOCALAPPDATA%\\FixAI\\sessions\\<thread_id> safely without traversal."""
    root = base_dir if base_dir is not None else get_app_data_dir()
    safe_id = thread_id if is_safe_thread_id(thread_id) else (re.sub(r"[^A-Za-z0-9_-]", "_", thread_id) or "invalid-session")
    return Path(root) / "sessions" / safe_id


_AGENT_LOGGER: Optional[logging.Logger] = None


def setup_agent_logger(log_dir: Optional[Path] = None) -> logging.Logger:
    """Configure sanitized file logging to %LOCALAPPDATA%\\FixAI\\logs\\agent.log."""
    global _AGENT_LOGGER
    resolved_dir = Path(log_dir) if log_dir is not None else (get_app_data_dir() / "logs")
    resolved_dir.mkdir(parents=True, exist_ok=True)
    log_path = resolved_dir / "agent.log"

    logger = logging.getLogger("fixai.agent")
    logger.setLevel(logging.INFO)
    # Replace existing file handler if log_dir changed
    for h in list(logger.handlers):
        if isinstance(h, logging.FileHandler):
            if Path(h.baseFilename) == log_path.resolve():
                _AGENT_LOGGER = logger
                return logger
            logger.removeHandler(h)
            h.close()

    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    logger.propagate = False
    _AGENT_LOGGER = logger
    return logger


def log_agent_event(level: str, message: str) -> None:
    """Write a secret-redacted message to agent.log."""
    logger = _AGENT_LOGGER or setup_agent_logger()
    clean = redact_secrets(message)
    lvl = level.upper()
    if lvl == "ERROR":
        logger.error(clean)
    elif lvl == "WARNING":
        logger.warning(clean)
    else:
        logger.info(clean)


class PhaseJournal:
    """Manages per-session phase.txt state journaling and secret-redacted log.txt."""

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = Path(session_dir)
        self.phase_file = self.session_dir / "phase.txt"
        self.log_file = self.session_dir / "log.txt"

    def write_phase(self, phase: int, status: str) -> None:
        """Atomically persist the phase journal JSON."""
        self.session_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"phase": int(phase), "status": status})
        tmp = self.phase_file.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.phase_file)

    def read_phase(self) -> Dict[str, Any]:
        """Read current phase journal state, defaulting to phase 1 PENDING."""
        if not self.phase_file.is_file():
            return {"phase": 1, "status": "PENDING"}
        try:
            data = json.loads(self.phase_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "phase" in data and "status" in data:
                return data
        except (OSError, ValueError):
            pass
        return {"phase": 1, "status": "PENDING"}

    def append_log(self, header: str, stdout: str, stderr: str) -> None:
        """Append redacted execution output to log.txt without storing secrets."""
        self.session_dir.mkdir(parents=True, exist_ok=True)
        clean_out = redact_secrets(stdout)
        clean_err = redact_secrets(stderr)
        entry = f"=== {header} ===\n"
        if clean_out:
            entry += f"[STDOUT]\n{clean_out}\n"
        if clean_err:
            entry += f"[STDERR]\n{clean_err}\n"
        with self.log_file.open("a", encoding="utf-8") as fh:
            fh.write(entry)


def build_powershell_command(script_text: str) -> List[str]:
    """Build a non-interactive Windows PowerShell command list."""
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        script_text,
    ]


# Type alias for injectable async mock/custom subprocess executors:
# (cmd, env, phase_index, timeout) -> tuple[int, str, str]
SubprocessExecutor = Callable[
    [List[str], Dict[str, str], int, float],
    Awaitable[tuple[int, str, str]],
]


async def run_phase_with_watchdog(
    cmd: List[str],
    phase_index: int = 1,
    total_phases: int = 1,
    timeout: float = DEFAULT_PHASE_TIMEOUT_SECONDS,
    *,
    script_text: Optional[str] = None,
    session_dir: Optional[Path] = None,
    update_phase_journal: bool = True,
    subprocess_executor: Optional[SubprocessExecutor] = None,
) -> PhaseResult:
    """Execute a phase inside a Windows Job Object with a resetting watchdog timer."""
    if script_text is not None:
        assert_script_safe(script_text)

    sanitized_env = build_sanitized_env()
    journal = PhaseJournal(session_dir) if session_dir is not None else None
    if journal is not None and update_phase_journal:
        journal.write_phase(phase_index, "RUNNING")

    started = time.perf_counter()

    if subprocess_executor is not None:
        try:
            exit_code, stdout, stderr = await asyncio.wait_for(
                subprocess_executor(cmd, sanitized_env, phase_index, timeout),
                timeout=timeout,
            )
            timed_out = False
        except asyncio.TimeoutError:
            exit_code, stdout, stderr = (99, "", f"Phase {phase_index} timed out after {timeout}s")
            timed_out = True
    else:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=sanitized_env,
            creationflags=creationflags,
        )
        with WindowsJobObject() as job:
            job.assign_pid(proc.pid)
            try:
                raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                stdout = raw_out.decode("utf-8", errors="replace")
                stderr = raw_err.decode("utf-8", errors="replace")
                exit_code = int(proc.returncode if proc.returncode is not None else 99)
                timed_out = False
            except asyncio.TimeoutError:
                job.terminate(exit_code=99)
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=2.0)
                    stdout = raw_out.decode("utf-8", errors="replace")
                    stderr = raw_err.decode("utf-8", errors="replace")
                except Exception:
                    stdout, stderr = ("", "")
                if not stderr:
                    stderr = f"Phase {phase_index} timed out after {timeout} seconds."
                exit_code = 99
                timed_out = True

    duration = round(time.perf_counter() - started, 3)
    clean_stdout = redact_secrets(stdout)
    clean_stderr = redact_secrets(stderr)
    classification = classify_exit_code(
        exit_code,
        timed_out=timed_out,
        current_phase=phase_index,
        total_phases=total_phases,
    )

    if journal is not None:
        journal.append_log(f"Phase {phase_index} (exit={exit_code}, {classification})", clean_stdout, clean_stderr)
        if update_phase_journal:
            if classification == "reboot_requested":
                journal.write_phase(phase_index + 1, "REBOOT_REQUESTED")
            elif classification == "success":
                status_val = "COMPLETED" if phase_index >= total_phases else "PENDING"
                journal.write_phase(phase_index, status_val)
            elif classification == "fatal":
                journal.write_phase(phase_index, "FAILED")

    reason = ""
    if timed_out:
        reason = f"Phase timed out after {timeout}s"
    elif classification == "fatal":
        reason = clean_stderr.strip() or f"Phase {phase_index} failed with exit code {exit_code}"
    elif classification == "retryable":
        reason = clean_stderr.strip() or f"Phase {phase_index} requested retry (exit {exit_code})"
    elif classification == "reboot_requested":
        reason = f"Phase {phase_index} requested controlled reboot (exit 100)"

    return PhaseResult(
        exit_code=exit_code,
        stdout=clean_stdout,
        stderr=clean_stderr,
        classification=classification,
        fatal=(classification == "fatal"),
        retryable=(classification == "retryable"),
        reboot_requested=(classification == "reboot_requested"),
        timed_out=timed_out,
        reason=reason,
        phase_index=phase_index,
        duration_seconds=duration,
    )


def restrict_administrators_acl(path: Path, *, is_dir: bool = False) -> None:
    """Restrict DACL to Administrators/SYSTEM on Windows, or 0700/0600 on POSIX."""
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o700 if is_dir else 0o600)
        except OSError:
            pass
        return
    perm = "(OI)(CI)F" if is_dir else "(F)"
    try:
        subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"*S-1-5-32-544:{perm}",
                f"*S-1-5-18:{perm}",
            ],
            capture_output=True,
            check=False,
        )
    except Exception:
        pass


def is_transient_lock_error(stderr: str) -> bool:
    """Return True if stderr matches a transient Windows file, registry, or service lock."""
    return bool(stderr and TRANSIENT_LOCK_ERROR_RE.search(stderr))


async def run_phase_with_lock_retry(
    cmd: List[str],
    phase_index: int = 1,
    total_phases: int = 1,
    timeout: float = DEFAULT_PHASE_TIMEOUT_SECONDS,
    *,
    script_text: Optional[str] = None,
    session_dir: Optional[Path] = None,
    update_phase_journal: bool = True,
    subprocess_executor: Optional[SubprocessExecutor] = None,
    backoff_delays: Sequence[float] = TRANSIENT_LOCK_BACKOFF_SECONDS,
) -> PhaseResult:
    """Run a phase with 5-attempt exponential backoff (1s, 2s, 4s, 8s, 16s) on transient locks."""
    result = await run_phase_with_watchdog(
        cmd,
        phase_index=phase_index,
        total_phases=total_phases,
        timeout=timeout,
        script_text=script_text,
        session_dir=session_dir,
        update_phase_journal=update_phase_journal,
        subprocess_executor=subprocess_executor,
    )
    for delay in backoff_delays:
        if result.exit_code == 0 or result.reboot_requested or result.timed_out:
            break
        if not is_transient_lock_error(result.stderr):
            break
        await asyncio.sleep(delay)
        result = await run_phase_with_watchdog(
            cmd,
            phase_index=phase_index,
            total_phases=total_phases,
            timeout=timeout,
            script_text=script_text,
            session_dir=session_dir,
            update_phase_journal=update_phase_journal,
            subprocess_executor=subprocess_executor,
        )
    return result


def build_tier2_health_check_script() -> str:
    """Build Tier 2 post-phase connectivity, DNS resolution, and core service health check."""
    return (
        "$ErrorActionPreference = 'Stop'; "
        "$adapters = @(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.Status -eq 'Up' }); "
        "if ($adapters.Count -eq 0) { Write-Error 'No active network adapters up'; exit 99 }; "
        "try { Resolve-DnsName -Name 'localhost' -ErrorAction Stop | Out-Null } "
        "catch { Write-Error 'DNS resolution check failed'; exit 99 }; "
        "foreach ($svcName in @('Dnscache', 'Dhcp', 'BFE')) { "
        "  $svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue; "
        "  if ($svc -and $svc.StartType -ne 'Disabled' -and $svc.Status -ne 'Running') { "
        "    Write-Error \"Core service $svcName is not running ($($svc.Status))\"; exit 99 "
        "  } "
        "}; "
        "exit 0"
    )


async def run_tier2_health_gate_and_rollback(
    *,
    phase_index: int,
    total_phases: int,
    rollback_code: Optional[str],
    timeout: float = 60.0,
    session_dir: Optional[Path] = None,
    subprocess_executor: Optional[SubprocessExecutor] = None,
) -> tuple[bool, PhaseResult, Optional[Dict[str, Any]]]:
    """Execute Tier 2 health gate; on failure/timeout, dispatch state.rollback_code in-process."""
    health_script = build_tier2_health_check_script()
    health_res = await run_phase_with_watchdog(
        build_powershell_command(health_script),
        phase_index=phase_index,
        total_phases=total_phases,
        timeout=timeout,
        script_text=health_script,
        session_dir=session_dir,
        update_phase_journal=False,
        subprocess_executor=subprocess_executor,
    )
    if health_res.exit_code == 0 and not health_res.fatal:
        return (True, health_res, None)

    rb_output: Optional[Dict[str, Any]] = None
    if rollback_code and rollback_code.strip():
        rb_res = await run_phase_with_watchdog(
            build_powershell_command(rollback_code),
            phase_index=1,
            total_phases=1,
            timeout=max(timeout, DEFAULT_PHASE_TIMEOUT_SECONDS),
            script_text=rollback_code,
            session_dir=session_dir,
            update_phase_journal=False,
            subprocess_executor=subprocess_executor,
        )
        rb_output = {
            **rb_res.model_dump(),
            "succeeded": rb_res.exit_code == 0 and not rb_res.fatal,
            "in_process_watchdog": True,
        }

    return (False, health_res, rb_output)


# ---------------------------------------------------------------------------
# Interactive Reboot Handshake Protocol
# ---------------------------------------------------------------------------


class _LUID(Structure):
    _fields_ = [("LowPart", c_uint32), ("HighPart", c_int32)]


class _LUID_AND_ATTRIBUTES(Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", c_uint32)]


class _TOKEN_PRIVILEGES(Structure):
    _fields_ = [("PrivilegeCount", c_uint32), ("Privileges", _LUID_AND_ATTRIBUTES * 1)]


def resolve_app_executable() -> str:
    """Resolve packaged FixAI.exe path when available, else fallback to sys.executable."""
    env_exe = os.environ.get("FIXAI_APP_EXE", "").strip()
    if env_exe and Path(env_exe).is_file():
        return env_exe
    cur = Path(sys.executable).resolve()
    for parent in [cur.parent, cur.parent.parent, cur.parent.parent.parent]:
        candidate = parent / "FixAI.exe"
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def resolve_interactive_user() -> Optional[str]:
    """Resolve active interactive desktop user via WTSQueryUserToken on Windows."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        wtsapi32 = ctypes.windll.wtsapi32
        advapi32 = ctypes.windll.advapi32

        session_id = kernel32.WTSGetActiveConsoleSessionId()
        if session_id == 0xFFFFFFFF:
            return None

        h_token = c_void_p()
        if not wtsapi32.WTSQueryUserToken(c_uint32(session_id), byref(h_token)):
            return None

        try:
            needed = c_uint32(0)
            advapi32.GetTokenInformation(h_token, 1, None, 0, byref(needed))  # TokenUser = 1
            if needed.value == 0:
                return None
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(h_token, 1, buf, needed.value, byref(needed)):
                return None
            sid_ptr = ctypes.cast(buf, ctypes.POINTER(c_void_p))[0]

            name_len = c_uint32(256)
            dom_len = c_uint32(256)
            name_buf = ctypes.create_unicode_buffer(256)
            dom_buf = ctypes.create_unicode_buffer(256)
            sid_use = c_uint32(0)
            ok = advapi32.LookupAccountSidW(
                None,
                c_void_p(sid_ptr),
                name_buf,
                byref(name_len),
                dom_buf,
                byref(dom_len),
                byref(sid_use),
            )
            if ok and name_buf.value:
                return f"{dom_buf.value}\\{name_buf.value}" if dom_buf.value else name_buf.value
        finally:
            kernel32.CloseHandle(h_token)
    except Exception:
        return None
    return None


def enable_shutdown_privilege() -> bool:
    """Enable SeShutdownPrivilege on the current process token via AdjustTokenPrivileges."""
    if sys.platform != "win32":
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32
        TOKEN_ADJUST_PRIVILEGES = 0x0020
        TOKEN_QUERY = 0x0008
        SE_PRIVILEGE_ENABLED = 0x00000002

        h_token = c_void_p()
        if not advapi32.OpenProcessToken(
            c_void_p(kernel32.GetCurrentProcess()),
            TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
            byref(h_token),
        ):
            return False
        try:
            luid = _LUID()
            if not advapi32.LookupPrivilegeValueW(None, c_wchar_p("SeShutdownPrivilege"), byref(luid)):
                return False
            tp = _TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
            ok = bool(advapi32.AdjustTokenPrivileges(h_token, False, byref(tp), 0, None, None))
            return ok and kernel32.GetLastError() == 0
        finally:
            kernel32.CloseHandle(h_token)
    except Exception:
        return False


def build_reboot_resume_task_script(
    thread_id: str,
    app_executable: str,
    *,
    interactive_user: Optional[str] = None,
) -> str:
    """Generate the PowerShell script registering FixAI_RebootResume for the active user."""
    escaped_exe = escape_ps_single_quoted(app_executable)
    escaped_tid = escape_ps_single_quoted(thread_id)
    if interactive_user:
        escaped_user = escape_ps_single_quoted(interactive_user)
        user_expr = f"$user = '{escaped_user}'"
    else:
        user_expr = '$user = "$env:USERDOMAIN\\$env:USERNAME"'
    return (
        f"$arg = '--resume-session {escaped_tid}'; "
        f"$action = New-ScheduledTaskAction -Execute '{escaped_exe}' -Argument $arg; "
        f"{user_expr}; "
        "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user; "
        "$principal = New-ScheduledTaskPrincipal -UserId $user -RunLevel Highest; "
        f"Register-ScheduledTask -TaskName '{REBOOT_TASK_NAME}' "
        "-Action $action -Trigger $trigger -Principal $principal -Force"
    )


def initiate_reboot_handshake(
    thread_id: str,
    next_phase: int,
    db_manager: DatabaseManager,
    *,
    session_base_dir: Optional[Path] = None,
    app_executable: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Persist REBOOT_REQUESTED state, flush SQLite WAL, and stage interactive logon resume."""
    session_dir = get_session_dir(thread_id, base_dir=session_base_dir)
    journal = PhaseJournal(session_dir)
    journal.write_phase(next_phase, "REBOOT_REQUESTED")
    wal_result = db_manager.wal_checkpoint("FULL")

    exe = app_executable or resolve_app_executable()
    interactive_user = None if dry_run else resolve_interactive_user()
    register_script = build_reboot_resume_task_script(
        thread_id,
        exe,
        interactive_user=interactive_user,
    )

    if not dry_run and sys.platform == "win32":
        subprocess.run(
            build_powershell_command(register_script),
            check=True,
            capture_output=True,
            text=True,
            env=build_sanitized_env(),
        )
        priv_ok = enable_shutdown_privilege()
        rebooted = False
        if priv_ok:
            EWX_REBOOT = 0x00000002
            EWX_FORCEIFHUNG = 0x00000010
            rebooted = bool(ctypes.windll.user32.ExitWindowsEx(EWX_REBOOT | EWX_FORCEIFHUNG, 0))
        if not rebooted:
            subprocess.run(
                ["shutdown.exe", "/r", "/t", "0"],
                check=True,
                capture_output=True,
                text=True,
                env=build_sanitized_env(),
            )

    return {
        "thread_id": thread_id,
        "next_phase": next_phase,
        "status": "REBOOT_REQUESTED",
        "wal_checkpoint": wal_result,
        "task_name": REBOOT_TASK_NAME,
        "app_executable": exe,
        "interactive_user": interactive_user,
        "register_script": register_script,
        "dry_run": dry_run,
    }


def unregister_reboot_task(*, dry_run: bool = False) -> bool:
    """Unconditionally unregister FixAI_RebootResume on post-reboot resumption."""
    if dry_run or sys.platform != "win32":
        return False
    ps = f"Unregister-ScheduledTask -TaskName '{REBOOT_TASK_NAME}' -Confirm:$false -ErrorAction SilentlyContinue"
    result = subprocess.run(
        build_powershell_command(ps),
        capture_output=True,
        text=True,
        env=build_sanitized_env(),
    )
    return result.returncode == 0


async def prepare_post_reboot_resume(
    compiled_graph: Any,
    thread_id: str,
    *,
    session_base_dir: Optional[Path] = None,
) -> Optional[int]:
    """If phase.txt indicates REBOOT_REQUESTED, rewind checkpoint to script_runner for next phase."""
    session_dir = get_session_dir(thread_id, base_dir=session_base_dir)
    journal_state = PhaseJournal(session_dir).read_phase()
    if journal_state.get("status") != "REBOOT_REQUESTED":
        return None
    next_phase = int(journal_state.get("phase", 1))
    await compiled_graph.aupdate_state(
        {"configurable": {"thread_id": thread_id}},
        {
            "execution_output": None,
            "paused_node": None,
            "ready_to_pause": False,
        },
        as_node="script_completion",
    )
    return next_phase


# ---------------------------------------------------------------------------
# Async Graph Runner (Safe-Stop & Delta Patching)
# ---------------------------------------------------------------------------


@dataclass
class RunnerOutcome:
    """Final or paused outcome returned by GraphRunner.run()."""

    status: str  # "completed" | "paused" | "reboot_requested" | "failed"
    paused_node: Optional[str] = None
    final_state: Dict[str, Any] = None  # type: ignore[assignment]
    visited_nodes: List[str] = None  # type: ignore[assignment]


class GraphRunner:
    """Executes a compiled LangGraph workflow with safe-stop interception and delta patching."""

    def __init__(
        self,
        compiled_graph: Any,
        db_manager: Optional[DatabaseManager] = None,
        on_event: Optional[Callable[[str, Dict[str, Any]], Awaitable[None] | None]] = None,
    ) -> None:
        self.compiled_graph = compiled_graph
        self.db_manager = db_manager
        self.on_event = on_event
        self.stop_requested = asyncio.Event()
        self.is_running = False
        self.paused_node: Optional[str] = None
        self.current_node: Optional[str] = None

    def request_stop(self) -> None:
        """Signal the runner to pause cleanly at the next ready_to_pause node."""
        self.stop_requested.set()

    def clear_stop(self) -> None:
        """Clear a pending safe-stop signal before resuming."""
        self.stop_requested.clear()
        self.paused_node = None

    async def _emit(self, event_type: str, payload: Dict[str, Any]) -> None:
        if self.on_event is None:
            return
        res = self.on_event(event_type, payload)
        if asyncio.iscoroutine(res):
            await res

    async def apply_conversation_delta(
        self,
        thread_id: str,
        delta: ConversationDelta,
        *,
        as_node: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Patch LangGraph state with a ConversationDelta via aupdate_state()."""
        patch = delta_to_state_patch(delta)
        config = {"configurable": {"thread_id": thread_id}}
        if "max_hypothesis_tries_increase" in patch:
            snapshot = await self.compiled_graph.aget_state(config)
            existing = int((snapshot.values or {}).get("max_hypothesis_tries_increase", 0)) if snapshot else 0
            patch["max_hypothesis_tries_increase"] = existing + int(patch["max_hypothesis_tries_increase"])
        if patch:
            if as_node is not None:
                await self.compiled_graph.aupdate_state(config, patch, as_node=as_node)
            else:
                await self.compiled_graph.aupdate_state(config, patch)
        if self.db_manager is not None:
            await asyncio.to_thread(self.db_manager.clear_conversation_delta, thread_id)
        return patch

    async def run(
        self,
        initial_input: Optional[Dict[str, Any]],
        thread_id: str,
        *,
        runtime_deps: Any = None,
        recursion_limit: int = 60,
    ) -> RunnerOutcome:
        """Stream graph execution until completion or safe-stop boundary."""
        self.is_running = True
        self.paused_node = None
        visited_nodes: List[str] = []

        config: Dict[str, Any] = {
            "configurable": {"thread_id": thread_id},
            "recursion_limit": recursion_limit,
        }
        if runtime_deps is not None:
            config["configurable"]["deps"] = runtime_deps

        pending_parallel_tasks = 0
        web_search_enabled = bool((initial_input or {}).get("web_search_enabled", True))
        if initial_input is None:
            snap = await self.compiled_graph.aget_state({"configurable": {"thread_id": thread_id}})
            if snap and snap.values:
                web_search_enabled = bool(snap.values.get("web_search_enabled", True))

        try:
            async for mode_name, item in self.compiled_graph.astream(
                initial_input,
                config=config,
                stream_mode=["tasks", "updates"],
            ):
                if mode_name == "tasks":
                    if isinstance(item, dict) and "input" in item and item.get("name"):
                        node_name = str(item["name"])
                        if node_name.startswith("__"):
                            continue
                        self.current_node = node_name
                        step_key = node_name
                        display_override: Optional[str] = None
                        inp = item.get("input")
                        if node_name == "Evidence_SubGraph" and inp is not None:
                            cid = inp.get("parallel_chain_id") if isinstance(inp, dict) else getattr(inp, "parallel_chain_id", None)
                            task_txt = inp.get("task") if isinstance(inp, dict) else getattr(inp, "task", "")
                            if cid:
                                step_key = f"Evidence_SubGraph:{cid}"
                            if task_txt:
                                display_override = f"Evidence: {str(task_txt)[:42]}"
                        elif node_name == "web_search" and isinstance(inp, dict):
                            sid = inp.get("parallel_search_id")
                            if sid:
                                step_key = f"web_search:{sid}"
                        await self._emit(
                            "node_start",
                            {
                                "node": node_name,
                                "step_key": step_key,
                                "display_name": display_override,
                            },
                        )
                    continue

                if not isinstance(item, dict):
                    continue
                meta = item.get("__metadata__")
                if isinstance(meta, dict) and meta.get("cached"):
                    continue

                for node_name, node_update in item.items():
                    if str(node_name).startswith("__"):
                        continue
                    self.current_node = node_name
                    visited_nodes.append(node_name)
                    await self._emit(
                        "node_complete",
                        {
                            "node": node_name,
                            "update": node_update if isinstance(node_update, dict) else {},
                        },
                    )

                    if not isinstance(node_update, dict):
                        continue

                    if "web_search_enabled" in node_update:
                        web_search_enabled = bool(node_update["web_search_enabled"])

                    if node_name in ("initiator", "hypothesis_generation"):
                        ev_list = node_update.get("evidence_required") or []
                        ws_list = (
                            (node_update.get("search_queries") or [])
                            if web_search_enabled
                            else []
                        )
                        if node_name == "initiator" or node_update.get("hypothesis_phase") == "info_gathering":
                            pending_parallel_tasks = min(len(ev_list), 3) + len(ws_list)

                    if node_name in ("Evidence_SubGraph", "web_search") and pending_parallel_tasks > 0:
                        pending_parallel_tasks -= 1

                    exec_out = node_update.get("execution_output")
                    if isinstance(exec_out, dict) and exec_out.get("reboot_requested"):
                        snapshot = await self.compiled_graph.aget_state(
                            {"configurable": {"thread_id": thread_id}}
                        )
                        if self.db_manager is not None:
                            await asyncio.to_thread(self.db_manager.wal_checkpoint, "FULL")
                        return RunnerOutcome(
                            status="reboot_requested",
                            paused_node=node_name,
                            final_state=dict(snapshot.values) if snapshot else node_update,
                            visited_nodes=visited_nodes,
                        )

                    # Mandatory interactive pauses (regardless of stop_requested)
                    paused_marker = node_update.get("paused_node")
                    mandatory_pause = (
                        paused_marker == "hypothesis_limit_hit"
                        or (
                            node_name == "rollback_infeasible_approval"
                            and node_update.get("proceed_without_rollback_approved") is None
                        )
                        or (
                            node_name == "verification_human_approval"
                            and node_update.get("approved_by_user") is None
                        )
                    )

                    parallel_barrier_clear = (
                        node_name not in ("Evidence_SubGraph", "web_search")
                        or pending_parallel_tasks <= 0
                    )

                    should_pause = mandatory_pause or (
                        self.stop_requested.is_set()
                        and bool(node_update.get("ready_to_pause"))
                        and parallel_barrier_clear
                    )

                    if should_pause:
                        self.paused_node = paused_marker or node_name
                        if self.db_manager is not None:
                            await asyncio.to_thread(
                                self.db_manager.update_session_status, thread_id, "paused"
                            )
                        reason = (
                            str(self.paused_node)
                            if mandatory_pause
                            else "user_stop_requested"
                        )
                        await self._emit(
                            "paused",
                            {
                                "node": self.paused_node,
                                "reason": reason,
                                "disable_resume": mandatory_pause,
                            },
                        )
                        snapshot = await self.compiled_graph.aget_state(
                            {"configurable": {"thread_id": thread_id}}
                        )
                        return RunnerOutcome(
                            status="paused",
                            paused_node=self.paused_node,
                            final_state=dict(snapshot.values) if snapshot else node_update,
                            visited_nodes=visited_nodes,
                        )

            snapshot = await self.compiled_graph.aget_state(
                {"configurable": {"thread_id": thread_id}}
            )
            final_values = dict(snapshot.values) if snapshot else {}
            return RunnerOutcome(
                status="completed",
                paused_node=None,
                final_state=final_values,
                visited_nodes=visited_nodes,
            )
        finally:
            self.is_running = False
            self.current_node = None
