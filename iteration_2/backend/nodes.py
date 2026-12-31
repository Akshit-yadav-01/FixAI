"""LangGraph diagnostic, security-audit, 3-tier rollback, and verification nodes."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys
from typing import Any, Dict, List, Optional

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field

from backend.credentials import get_api_key
from backend.db import cleanup_session_artifacts
from backend.guardrails import check_external_exposure, check_script_guardrails
from backend.hardware import HardwareInfo, detect_hardware
from backend.llm_factory import extract_message_text, invoke_structured_json
from backend.offline_manifest_verifier import compute_file_sha256
from backend.runner import (
    DEFAULT_PHASE_TIMEOUT_SECONDS,
    PS_TRANSIENT_LOCK_HELPER,
    PhaseJournal,
    PhaseResult,
    SubprocessExecutor,
    build_powershell_command,
    get_session_dir,
    restrict_administrators_acl,
    run_phase_with_lock_retry,
    run_phase_with_watchdog,
    run_tier2_health_gate_and_rollback,
)
from backend.state import (
    Evidence,
    HypothesisPhase,
    TroubleshooterState,
    WebSearch,
    build_security_auditor_inputs,
)

MAX_EVIDENCE_CONCURRENCY = 3
MAX_SECURITY_RETRIES = 2
MAX_SCRIPT_RETRIES = 2
MAX_ROLLBACK_INFO_RETRIES = 2
MAX_ROLLBACK_GEN_RETRIES = 2
MAX_ROLLBACK_EXEC_RETRIES = 2
MAX_VERIF_RETRIES = 2
BASE_MAX_HYPOTHESIS_TRIES = 3


# ---------------------------------------------------------------------------
# Structured LLM Response Schemas
# ---------------------------------------------------------------------------


class InitiatorPlan(BaseModel):
    exact_problem: str
    evidence_required: List[str] = Field(default_factory=list)
    search_queries: List[str] = Field(default_factory=list)


class HypothesisDecision(BaseModel):
    needs_more_info: bool = False
    current_hypothesis: Optional[str] = None
    extra_evidence_tasks: List[str] = Field(default_factory=list)
    extra_search_queries: List[str] = Field(default_factory=list)


class SecurityAuditDecision(BaseModel):
    approved: bool
    feedback: str = ""
    rollback_tier: str = "surgical"  # "surgical" | "network_watchdog" | "servicing_reboot"


class ScriptGenerationOutput(BaseModel):
    phases: List[str] = Field(default_factory=list)
    ps_code: str


class RollbackInfoPlan(BaseModel):
    rollback_feasible: bool = True
    capture_script: str = ""


class VerificationPlan(BaseModel):
    can_verify_using_code: bool = True
    verification_code: str = ""


# ---------------------------------------------------------------------------
# Runtime Dependencies & Helpers
# ---------------------------------------------------------------------------


@dataclass
class RuntimeDependencies:
    """Injectable runtime dependencies for production and deterministic testing."""

    llm: Any = None
    subprocess_executor: Optional[SubprocessExecutor] = None
    tavily_search_fn: Optional[Callable[[str, str], Awaitable[str] | str]] = None
    ui_notice_fn: Optional[Callable[[str], Awaitable[None] | None]] = None
    phase_timeout: float = DEFAULT_PHASE_TIMEOUT_SECONDS
    evidence_semaphore: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(MAX_EVIDENCE_CONCURRENCY)
    )
    session_base_dir: Optional[Path] = None
    program_data_dir: Optional[Path] = None
    mock_mode: bool = False
    auto_approve_verification: bool = False
    allow_proceed_without_rollback_in_mock: bool = False
    inject_exits: Dict[int, int] = field(default_factory=dict)
    hardware_detector: Callable[[], HardwareInfo] = detect_hardware


def get_deps(config: Optional[RunnableConfig]) -> RuntimeDependencies:
    """Extract RuntimeDependencies from LangGraph RunnableConfig or return defaults."""
    if config and isinstance(config, dict):
        configurable = config.get("configurable") or {}
        deps = configurable.get("deps")
        if isinstance(deps, RuntimeDependencies):
            return deps
    return RuntimeDependencies()


def get_program_data_staging_dir(thread_id: str, deps: RuntimeDependencies) -> Path:
    """Return Tier 3 OS-volume staging directory (%ProgramData%\\FixAI\\staging\\<id>)."""
    base = deps.program_data_dir or (
        Path(os.environ.get("ProgramData", "C:\\ProgramData")) / "FixAI"
    )
    return Path(base) / "staging" / thread_id


def ensure_program_data_staging_dir(thread_id: str, deps: RuntimeDependencies) -> Path:
    """Create Tier 3 staging directory and enforce Administrators-only ACL on Windows."""
    t3_dir = get_program_data_staging_dir(thread_id, deps)
    t3_dir.mkdir(parents=True, exist_ok=True)
    restrict_administrators_acl(t3_dir, is_dir=True)
    return t3_dir


def classify_rollback_tier(ps_code: Optional[str]) -> str:
    """Deterministically classify rollback tier from target commands/paths."""
    if not ps_code:
        return "surgical"
    lower = ps_code.lower()
    if any(
        marker in lower
        for marker in ("system32", "driverstore", "pnputil", "dism", "vssadmin", "sfc ")
    ):
        return "servicing_reboot"
    if any(
        marker in lower
        for marker in (
            "netsh",
            "winsock",
            "set-netadapter",
            "restart-netadapter",
            "set-dnsclientserveraddress",
            "advfirewall",
            "restart-service",
            "stop-service",
            "start-service",
            "set-service",
        )
    ):
        return "network_watchdog"
    return "surgical"


def _extract_phase_blocks(ps_code: str) -> List[tuple[str, int, int]]:
    """Locate `function Invoke-PhaseN { ... }` spans across single-line or multi-line scripts."""
    blocks: List[tuple[str, int, int]] = []
    n = len(ps_code)
    for match in re.finditer(r"(?i)\bfunction\s+Invoke-Phase(\d+)\s*\{", ps_code):
        idx = match.end() - 1
        depth = 0
        in_single = False
        in_double = False
        end_idx: Optional[int] = None
        while idx < n:
            ch = ps_code[idx]
            if in_single:
                if ch == "'":
                    if idx + 1 < n and ps_code[idx + 1] == "'":
                        idx += 2
                        continue
                    in_single = False
            elif in_double:
                if ch == "`" and idx + 1 < n:
                    idx += 2
                    continue
                if ch == '"':
                    in_double = False
            else:
                if ch == "'":
                    in_single = True
                elif ch == '"':
                    in_double = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end_idx = idx + 1
                        break
            idx += 1
        if end_idx is not None:
            blocks.append((match.group(1), match.start(), end_idx))
    return blocks


def split_script_into_phases(
    ps_code: str,
    phase_names: Optional[List[str]] = None,
    *,
    session_dir: Optional[Path] = None,
    use_phase_txt_wrapper: bool = False,
) -> List[str]:
    """Extract Invoke-PhaseN blocks or package a script into atomic phase scripts."""
    blocks = _extract_phase_blocks(ps_code)
    if blocks:
        parts: List[str] = []
        cursor = 0
        for _, start_pos, end_pos in blocks:
            outside = ps_code[cursor:start_pos]
            cleaned_outside = re.sub(r"(?im)\bInvoke-Phase\d+\b\s*;?", "", outside).strip(" \t\r\n;")
            if cleaned_outside:
                parts.append(cleaned_outside)
            parts.append(ps_code[start_pos:end_pos].strip())
            cursor = end_pos
        tail = ps_code[cursor:]
        cleaned_tail = re.sub(r"(?im)\bInvoke-Phase\d+\b\s*;?", "", tail).strip(" \t\r\n;")
        if cleaned_tail:
            parts.append(cleaned_tail)
        defs_only = "\n".join(parts).strip()
        if use_phase_txt_wrapper and session_dir is not None:
            phase_txt = str(Path(session_dir) / "phase.txt").replace("'", "''")
            return [
                (
                    "$ErrorActionPreference = 'Stop'\n"
                    f"{PS_TRANSIENT_LOCK_HELPER}\n"
                    f"{defs_only}\n"
                    f"$__phaseInfo = Get-Content -Path '{phase_txt}' -Raw | ConvertFrom-Json\n"
                    "$__phaseNum = [int]$__phaseInfo.phase\n"
                    "& \"Invoke-Phase$__phaseNum\""
                )
                for _ in blocks
            ]
        return [
            f"{defs_only}\nInvoke-Phase{phase_num}"
            for phase_num, _, _ in blocks
        ]

    if phase_names and len(phase_names) > 1:
        # Wrap single-block multi-phase scripts into Invoke-Phase1..N so total_phases > 1
        wrapped = [ps_code]
        for idx in range(2, len(phase_names) + 1):
            wrapped.append(f"# Phase {idx}: {phase_names[idx - 1]}\nexit 0")
        return wrapped
    return [ps_code]


def cleanup_session_staging(thread_id: str, deps: RuntimeDependencies) -> None:
    """Remove temporary snapshot/staging directories ONLY after resolution or clean rollback.

    Preserves `phase.txt` and sanitized `log.txt` until `delete_session`.
    """
    session_dir = get_session_dir(thread_id, base_dir=deps.session_base_dir)
    if session_dir.is_dir():
        for entry in list(session_dir.iterdir()):
            if entry.name in ("phase.txt", "log.txt"):
                continue
            try:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()
            except OSError:
                pass

    t3_dir = get_program_data_staging_dir(thread_id, deps)
    if t3_dir.exists():
        shutil.rmtree(t3_dir, ignore_errors=True)


async def _invoke_structured(llm: Any, schema: type[BaseModel], system_prompt: str, user_prompt: str) -> Any:
    """Invoke a LangChain chat model with structured output (or JSON Schema mode for llama.cpp)."""
    return await invoke_structured_json(
        llm,
        schema,
        [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)],
    )


async def _invoke_text(llm: Any, system_prompt: str, user_prompt: str) -> str:
    """Invoke a LangChain chat model and return plain text content."""
    resp = await llm.ainvoke(
        [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
    )
    return extract_message_text(resp)


def _strip_markdown_fences(code: str) -> str:
    text = code.strip()
    match = re.search(
        r"```(?:powershell|pwsh|ps1|ps)?\s*\r?\n(.*?)\r?\n```",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if match:
        return match.group(1).strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _build_mock_subprocess_executor(
    deps: RuntimeDependencies,
    *,
    apply_fault_injection: bool = False,
) -> SubprocessExecutor:
    """Deterministic async mock PowerShell executor honoring --inject-exit fault injection."""

    async def _mock_exec(
        cmd: List[str],
        env: Dict[str, str],
        phase_index: int,
        timeout: float,
    ) -> tuple[int, str, str]:
        script = cmd[-1] if cmd else ""
        if apply_fault_injection and phase_index in deps.inject_exits:
            code = deps.inject_exits[phase_index]
            if code == 99:
                return (99, "", f"Injected fatal failure in phase {phase_index}")
            if 1 <= code <= 98:
                return (code, "", f"Injected retryable error {code} in phase {phase_index}")
            if code == 100:
                return (100, f"Phase {phase_index} requested reboot", "")
            return (code, "", f"Injected exit {code}")

        if "Get-Service" in script:
            return (0, "Name: Audiosrv | Status: Stopped | StartType: Disabled", "")
        if "Get-PnpDevice" in script:
            return (0, "FriendlyName: Realtek(R) Audio | Status: OK", "")
        if "reg export" in script or "backup.reg" in script or "PreRepairSnapshot" in script:
            return (0, "Snapshot captured successfully.", "")
        if "Rollback" in script or "reg import" in script or "Set-Service" in script:
            return (0, "Audiosrv StartType=Automatic Status=Running", "")
        return (0, "Mock PowerShell command completed with exit 0.", "")

    return _mock_exec


def _get_executor(
    deps: RuntimeDependencies,
    *,
    apply_fault_injection: bool = False,
) -> Optional[SubprocessExecutor]:
    if deps.subprocess_executor is not None:
        return deps.subprocess_executor
    if deps.mock_mode:
        return _build_mock_subprocess_executor(deps, apply_fault_injection=apply_fault_injection)
    return None


def _collect_deterministic_user_facts(hw: HardwareInfo) -> List[str]:
    """Gather objective OS and hardware facts deterministically (never from user chat)."""
    facts = [
        f"OS: {platform.system()} {platform.release()} (Build {platform.version()})",
        f"Architecture: {platform.machine()}",
        f"Total RAM: {hw.total_ram_gb} GB",
        f"Preferred AI Backend: {hw.preferred_backend}",
    ]
    if hw.primary_gpu is not None:
        facts.append(
            f"Primary GPU: {hw.primary_gpu.name} "
            f"(Vendor={hw.primary_gpu.vendor_name}, VRAM={hw.primary_gpu.dedicated_vram_gb} GB)"
        )
    return facts


# ---------------------------------------------------------------------------
# Graph Nodes
# ---------------------------------------------------------------------------


async def intake(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Determine OS facts via hardware.py + platform queries and configure Tavily bypass."""
    deps = get_deps(config)
    try:
        hw = deps.hardware_detector()
    except Exception:
        hw = HardwareInfo()

    facts = _collect_deterministic_user_facts(hw)
    os_name = f"Windows {platform.release()}" if sys.platform == "win32" else state.os_name

    tavily_available = False
    if state.web_search_enabled:
        if deps.tavily_search_fn is not None:
            tavily_available = True
        elif not deps.mock_mode:
            tavily_available = get_api_key("tavily") is not None

    return {
        "os_name": os_name,
        "exact_problem": state.exact_problem or state.user_message.strip(),
        "user_facts": facts,
        "web_search_enabled": bool(state.web_search_enabled and tavily_available),
        "ready_to_pause": True,
        "paused_node": "intake",
    }


async def initiator(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Plan initial local diagnostic evidence tasks and optional web search queries."""
    deps = get_deps(config)

    if deps.llm is not None and not deps.mock_mode:
        web_note = (
            "Web search is AVAILABLE."
            if state.web_search_enabled
            else "External web search is OFFLINE; set search_queries=[] and use local diagnostics only."
        )
        plan: InitiatorPlan = await _invoke_structured(
            deps.llm,
            InitiatorPlan,
            "You are a Windows troubleshooting planner. Output concise evidence collection tasks.",
            (
                f"Problem: {state.exact_problem or state.user_message}\n"
                f"Known system facts: {state.user_facts}\n"
                f"{web_note}\n"
                "Generate up to 3 read-only diagnostic tasks."
            ),
        )
        queries = plan.search_queries if state.web_search_enabled else []
        tasks = plan.evidence_required[:MAX_EVIDENCE_CONCURRENCY]
        exact = plan.exact_problem or state.exact_problem
    else:
        exact = state.exact_problem or state.user_message or "Windows diagnostic issue"
        tasks = [
            f"Check Windows service status related to: {exact}",
            f"Inspect recent Windows System event logs and PnP device health for: {exact}",
        ]
        queries = [f"Windows troubleshooting {exact}"] if state.web_search_enabled else []

    return {
        "exact_problem": exact,
        "evidence_required": tasks,
        "search_queries": queries if state.web_search_enabled else [],
        "hypothesis_phase": HypothesisPhase.INITIAL,
        "ready_to_pause": True,
        "paused_node": "initiator",
    }


# ---------------------------------------------------------------------------
# Evidence SubGraph Nodes (Evidence_SubGraph)
# ---------------------------------------------------------------------------


async def generate_evidence_code(state: Evidence, config: RunnableConfig) -> Dict[str, Any]:
    """Generate a read-only PowerShell script for a single evidence task."""
    deps = get_deps(config)
    if deps.llm is not None and not deps.mock_mode:
        code = await _invoke_text(
            deps.llm,
            (
                "Generate a strictly read-only PowerShell diagnostic snippet. Return code only. "
                "When running multiple queries/commands in one snippet, pipe each command through "
                "'| Format-List | Out-String' or wrap sections with Write-Output so PowerShell "
                "never drops subsequent command outputs due to table formatting."
            ),
            f"Task: {state.task}\nPrevious security feedback: {state.security_issues or 'None'}",
        )
        code = _strip_markdown_fences(code)
    else:
        if "service" in state.task.lower():
            code = "Get-Service -Name Audiosrv, AudioEndpointBuilder -ErrorAction SilentlyContinue | Format-List Name, Status, StartType"
        else:
            code = "Get-PnpDevice -Class AudioEndpoint, MEDIA -ErrorAction SilentlyContinue | Select-Object FriendlyName, Status"

    return {
        "code": code,
        "security_issues": None,
    }


async def security_issues_evidence(state: Evidence, config: RunnableConfig) -> Dict[str, Any]:
    """Audit evidence PowerShell code for safety (NEVER receives user_steering_notes)."""
    deps = get_deps(config)
    guardrail = check_script_guardrails(state.code)
    if not guardrail.allowed:
        return {"security_issues": "; ".join(guardrail.violations)}

    if deps.llm is not None and not deps.mock_mode:
        try:
            decision: SecurityAuditDecision = await _invoke_structured(
                deps.llm,
                SecurityAuditDecision,
                "You audit read-only PowerShell diagnostic scripts. Reject any state mutation, port-opening, or unsafe command.",
                f"Script:\n{state.code}",
            )
        except Exception as exc:
            return {"security_issues": f"Evidence security audit failed ({exc}); failing closed."}
        if not decision.approved:
            return {"security_issues": decision.feedback or "Evidence script rejected by security audit"}

    return {"security_issues": None}


async def run_evidence_code(state: Evidence, config: RunnableConfig) -> Dict[str, Any]:
    """Execute an audited evidence script under the max-3 concurrency cap and Job Object."""
    deps = get_deps(config)
    guardrail = check_script_guardrails(state.code)
    if not guardrail.allowed:
        return {
            "stdout_or_stderr": "; ".join(guardrail.violations),
            "security_issues": "; ".join(guardrail.violations),
        }

    exec_code = state.code
    is_real_ps = deps.subprocess_executor is None and not deps.mock_mode
    if is_real_ps and "$ErrorActionPreference" not in exec_code:
        exec_code = f"$ErrorActionPreference = 'Stop'\n{exec_code}"

    async with deps.evidence_semaphore:
        result = await run_phase_with_watchdog(
            build_powershell_command(exec_code),
            phase_index=1,
            total_phases=1,
            timeout=min(deps.phase_timeout, 120.0),
            script_text=exec_code,
            subprocess_executor=_get_executor(deps),
        )
    combined = result.stdout if result.exit_code == 0 else (result.stderr or result.stdout)
    return {"stdout_or_stderr": combined.strip()}


async def evidence_output_to_llm(state: Evidence, config: RunnableConfig) -> Dict[str, Any]:
    """Summarize raw diagnostic evidence output into structured Evidence fields."""
    deps = get_deps(config)
    raw_output = (state.stdout_or_stderr or "").strip()
    if deps.llm is not None and not deps.mock_mode:
        output_text = (
            raw_output
            if raw_output
            else "(empty output - command exited 0 cleanly with 0 matching items returned)"
        )
        summary = await _invoke_text(
            deps.llm,
            (
                "Summarize this PowerShell diagnostic output concisely in 1-2 sentences, "
                "noting what the code checked if the output was empty."
            ),
            f"Task: {state.task}\nCode: {state.code}\nOutput:\n{output_text}",
        )
    else:
        summary = (
            raw_output
            or f"Command completed cleanly with empty output (0 matching items) for: {state.task}"
        )

    return {
        "code_summary": f"Ran check for: {state.task}",
        "result_summary": summary.strip(),
        "to_include_result": True,
        "ready_to_pause": True,
    }


async def _emit_ui_notice(deps: RuntimeDependencies, message: str) -> None:
    if deps.ui_notice_fn is None:
        return
    try:
        res = deps.ui_notice_fn(message)
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        pass


async def web_search(state: Dict[str, Any], config: RunnableConfig) -> Dict[str, Any]:
    """Execute Tavily web search on-demand or bypass gracefully on offline/error."""
    deps = get_deps(config)
    query = str(state.get("query", "")).strip()
    search_id = str(state.get("parallel_search_id", "ws-0"))
    enabled = bool(state.get("web_search_enabled", True))

    if not enabled or not query:
        return {"web_search_results": []}

    if deps.tavily_search_fn is not None:
        try:
            res = deps.tavily_search_fn(query, "mock-tavily-key")
            if asyncio.iscoroutine(res):
                res = await res
            return {
                "web_search_results": [
                    WebSearch(parallel_search_id=search_id, query=query, result=str(res))
                ]
            }
        except Exception as exc:
            await _emit_ui_notice(
                deps,
                f"Tavily web search unavailable ({exc}). Proceeding with local diagnostics.",
            )
            return {"web_search_results": []}

    tavily_key = get_api_key("tavily")
    if not tavily_key:
        return {"web_search_results": []}

    try:
        from langchain_tavily import TavilySearch

        tool = TavilySearch(tavily_api_key=tavily_key, max_results=3)
        raw = await asyncio.to_thread(tool.invoke, {"query": query})
        return {
            "web_search_results": [
                WebSearch(parallel_search_id=search_id, query=query, result=json.dumps(raw))
            ]
        }
    except Exception as exc:
        # Runtime offline fallback: gracefully return empty results with a UI notice and continue locally
        await _emit_ui_notice(
            deps,
            f"Tavily web search unavailable ({exc}). Proceeding with local diagnostics.",
        )
        return {"web_search_results": []}
    finally:
        del tavily_key


# ---------------------------------------------------------------------------
# Hypothesis, Solution & Script Generation (Steering-Aware)
# ---------------------------------------------------------------------------


async def hypothesis_generation(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Synthesize root-cause hypothesis from evidence, user_facts, and user_steering_notes."""
    deps = get_deps(config)
    collected_counts: Dict[str, int] = {}
    for ev in state.collected_evidence:
        collected_counts[ev.task] = collected_counts.get(ev.task, 0) + 1
    pending_tasks: List[str] = []
    for task in state.evidence_required:
        if collected_counts.get(task, 0) > 0:
            collected_counts[task] -= 1
        else:
            pending_tasks.append(task)
    if pending_tasks:
        return {
            "hypothesis_phase": HypothesisPhase.INFO_GATHERING,
            "ready_to_pause": False,
            "paused_node": None,
        }

    max_tries = BASE_MAX_HYPOTHESIS_TRIES + state.max_hypothesis_tries_increase
    if state.hypothesis_tries >= max_tries:
        return {
            "ready_to_pause": True,
            "paused_node": "hypothesis_limit_hit",
        }

    tries = state.hypothesis_tries + 1
    evidence_summary = [
        f"- {ev.task}: {ev.result_summary or ev.stdout_or_stderr}"
        for ev in state.collected_evidence
        if ev.to_include_result
    ]

    if deps.llm is not None and not deps.mock_mode:
        web_note = (
            "If more information is needed, you may suggest extra_search_queries."
            if state.web_search_enabled
            else "Web search is disabled; set extra_search_queries=[] and use local checks only."
        )
        decision: HypothesisDecision = await _invoke_structured(
            deps.llm,
            HypothesisDecision,
            "You are a Windows troubleshooting diagnostician forming root-cause hypotheses.",
            (
                f"Problem: {state.exact_problem}\n"
                f"Evidence: {evidence_summary}\n"
                f"Web results: {[w.model_dump() for w in state.web_search_results]}\n"
                f"User suggested hypotheses: {state.user_suggested_hypotheses}\n"
                f"User steering notes: {state.user_steering_notes}\n"
                f"Known facts: {state.user_facts}\n"
                f"{web_note}"
            ),
        )
        if decision.needs_more_info and tries < max_tries and decision.extra_evidence_tasks:
            return {
                "hypothesis_tries": tries,
                "hypothesis_phase": HypothesisPhase.INFO_GATHERING,
                "evidence_required": decision.extra_evidence_tasks[:MAX_EVIDENCE_CONCURRENCY],
                "search_queries": decision.extra_search_queries if state.web_search_enabled else [],
                "ready_to_pause": False,
                "paused_node": None,
            }
        hypothesis_text = decision.current_hypothesis or "Windows service or driver configuration failure"
    else:
        if state.user_suggested_hypotheses:
            hypothesis_text = state.user_suggested_hypotheses[-1]
        elif any("Audiosrv" in line and "Stopped" in line for line in evidence_summary):
            hypothesis_text = "Windows Audio service (Audiosrv) startup type was set to Disabled and is stopped."
        else:
            hypothesis_text = f"Configuration or service fault causing: {state.exact_problem}"

    return {
        "hypothesis_tries": tries,
        "current_hypothesis": hypothesis_text,
        "hypothesis_history": [{"try": tries, "hypothesis": hypothesis_text}],
        "hypothesis_phase": HypothesisPhase.GENERATED,
        "search_queries": [],
        "ready_to_pause": True,
        "paused_node": "hypothesis_generation",
    }


async def solution_generation(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Generate a remediation plan honoring user_steering_notes and prior feedback."""
    deps = get_deps(config)
    hyp_idx = max(0, len(state.hypothesis_history) - 1)
    prior_solutions = [
        str(item.get("solution", ""))
        for item in (state.solution_history or [])[-5:]
        if isinstance(item, dict) and item.get("solution")
    ]
    if deps.llm is not None and not deps.mock_mode:
        solution_text = await _invoke_text(
            deps.llm,
            (
                "Propose a concrete, minimal Windows remediation action for the diagnosed hypothesis. "
                "CRITICAL REQUIREMENT: Every solution MUST be fully executable via Windows PowerShell "
                "on the local machine (an automated agent will translate this into PowerShell). "
                "NEVER propose manual human GUI navigation steps (such as 'Open Settings > ...', "
                "'Click Start', 'Open Device Manager and right-click...', or 'Reboot into BIOS'). "
                "If a Windows fix requires PowerShell/CLI/WMI/CIM/Registry/sc/netsh/DISM/pnputil commands, "
                "describe the exact automated PowerShell action. "
                "If prior feedback notes that automatic rollback was declined or infeasible, prefer an "
                "alternative PowerShell fix that supports capturing a pre-repair snapshot (registry/file/service "
                "baseline) if feasible; otherwise clearly state why no rollback-capable automated fix exists."
            ),
            (
                f"Problem: {state.exact_problem}\n"
                f"Hypothesis: {state.current_hypothesis}\n"
                f"User suggested solutions: {state.user_suggested_solutions}\n"
                f"User steering notes: {state.user_steering_notes}\n"
                f"Prior solutions tried/proposed: {prior_solutions}\n"
                f"Prior feedback: {state.solution_combined_feedbacks}\n"
                f"Security feedback: {state.security_feedback or 'None'}\n"
                f"Known facts: {state.user_facts}"
            ),
        )
    else:
        if state.user_suggested_solutions:
            solution_text = state.user_suggested_solutions[-1]
        else:
            solution_text = "Set Windows Audio service (Audiosrv) StartupType to Automatic and start the service."

    return {
        "current_solution": solution_text.strip(),
        "solution_history": [{"solution": solution_text.strip(), "hypothesis_index": hyp_idx}],
        "hypothesis_phase": HypothesisPhase.GENERATED,
        "script_retries": 0,
        "security_retries": 0,
        "rollback_info_retries": 0,
        "rollback_gen_retries": 0,
        "rollback_feasible": True,
        "proceed_without_rollback_approved": None,
        "pre_repair_snapshot": None,
        "rollback_code": None,
        "rollback_security_passed": False,
        "ready_to_pause": True,
        "paused_node": "solution_generation",
    }


async def script_generation(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Generate phased PowerShell remediation code for the current solution."""
    deps = get_deps(config)
    if deps.llm is not None and not deps.mock_mode:
        out: ScriptGenerationOutput = await _invoke_structured(
            deps.llm,
            ScriptGenerationOutput,
            (
                "Generate safe, idempotent Windows PowerShell remediation code split into multi-line "
                "Invoke-Phase1, Invoke-Phase2, etc. Use -ErrorAction Stop on mutations inside "
                "try { ... } catch { exit 99 }. Use exit 1-98 only for pre-mutation checks and "
                "exit 100 when a controlled reboot is required."
            ),
            (
                f"Solution: {state.current_solution}\n"
                f"User steering notes: {state.user_steering_notes}\n"
                f"Known facts: {state.user_facts}\n"
                f"Security feedback: {state.security_feedback or 'None'}\n"
                f"Previous execution output: {state.execution_output}"
            ),
        )
        ps_code = _strip_markdown_fences(out.ps_code)
        phases = out.phases or ["Phase 1"]
    else:
        ps_code = (
            "function Invoke-Phase1 {\n"
            "    try {\n"
            "        Set-Service -Name Audiosrv -StartupType Automatic -ErrorAction Stop\n"
            "        Start-Service -Name Audiosrv -ErrorAction Stop\n"
            "    } catch {\n"
            "        exit 99\n"
            "    }\n"
            "}\n"
            "Invoke-Phase1"
        )
        phases = ["Configure and start Audiosrv"]

    return {
        "ps_code": ps_code,
        "gen_script_phases": phases,
        "security_verdict": None,
        "security_feedback": None,
        "ready_to_pause": False,
        "paused_node": None,
    }


# ---------------------------------------------------------------------------
# Security Audit & Pre-Generated Rollback Nodes (NO user_steering_notes!)
# ---------------------------------------------------------------------------


async def security_auditor(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Audit remediation script using ONLY objective facts (strictly NO steering notes)."""
    deps = get_deps(config)
    audit_inputs = build_security_auditor_inputs(state)
    ps_code = str(audit_inputs.get("script") or "")

    guardrail = check_script_guardrails(ps_code)
    if not guardrail.allowed:
        return {
            "security_verdict": "rejected",
            "security_feedback": "; ".join(guardrail.violations),
            "security_retries": state.security_retries + 1,
            "ready_to_pause": True,
            "paused_node": "security_auditor",
        }

    tier = classify_rollback_tier(ps_code)
    exposure = check_external_exposure(ps_code)

    if deps.llm is not None and not deps.mock_mode:
        exposure_note = (
            f"\nSTATIC EXPOSURE ALERT: {exposure.reasons}. Reject unless genuinely last resort "
            "with minimal scope AND explicit paired re-close/re-harden commands."
            if exposure.opens_external_surface
            else ""
        )
        try:
            decision: SecurityAuditDecision = await _invoke_structured(
                deps.llm,
                SecurityAuditDecision,
                (
                    "You are FixAI's security auditor. Evaluate the script strictly on "
                    "security, unauthorized persistence, privilege escalation, external exposure/open ports "
                    "(reject unless last resort with paired re-close commands), and target validity. "
                    "Classify rollback_tier as 'surgical', 'network_watchdog', or 'servicing_reboot'."
                ),
                (
                    f"Target OS: {audit_inputs['os_name']}\n"
                    f"Known system facts: {audit_inputs['user_facts']}\n"
                    f"Script:\n{ps_code}{exposure_note}"
                ),
            )
        except Exception as exc:
            return {
                "security_verdict": "rejected",
                "security_feedback": f"Security auditor failed ({exc}); failing closed.",
                "security_retries": state.security_retries + 1,
                "ready_to_pause": True,
                "paused_node": "security_auditor",
            }
        if not decision.approved:
            return {
                "security_verdict": "rejected",
                "security_feedback": decision.feedback or "Rejected by security auditor",
                "security_retries": state.security_retries + 1,
                "ready_to_pause": True,
                "paused_node": "security_auditor",
            }
        if decision.rollback_tier in ("surgical", "network_watchdog", "servicing_reboot"):
            tier = decision.rollback_tier
    elif exposure.opens_external_surface and not deps.mock_mode:
        return {
            "security_verdict": "rejected",
            "security_feedback": (
                "External exposure / port-opening script blocked because no security auditor LLM is available: "
                + "; ".join(exposure.reasons)
            ),
            "security_retries": state.security_retries + 1,
            "ready_to_pause": True,
            "paused_node": "security_auditor",
        }

    return {
        "security_verdict": "approved",
        "security_feedback": None,
        "rollback_tier": tier,
        "ready_to_pause": True,
        "paused_node": "security_auditor",
    }


async def rollback_info_collector(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Generate a pre-repair state-capture script tailored to state.rollback_tier."""
    deps = get_deps(config)
    session_dir = get_session_dir(state.thread_id, base_dir=deps.session_base_dir)
    t3_dir = (
        ensure_program_data_staging_dir(state.thread_id, deps)
        if state.rollback_tier == "servicing_reboot"
        else get_program_data_staging_dir(state.thread_id, deps)
    )

    if deps.llm is not None and not deps.mock_mode:
        plan: RollbackInfoPlan = await _invoke_structured(
            deps.llm,
            RollbackInfoPlan,
            (
                "Generate a read-only PowerShell pre-repair snapshot script tailored to the rollback tier. "
                "Use only built-in PowerShell cmdlets and Windows tools (e.g., reg export, Copy-Item, Export-Csv, Get-FileHash). "
                "Tier 'surgical': export registry keys / copy files with SHA-256 / record Get-Service. "
                "Tier 'network_watchdog': export firewall/DNS/adapter baseline. "
                "Tier 'servicing_reboot': export drivers via pnputil into staging."
            ),
            (
                f"Rollback Tier: {state.rollback_tier}\n"
                f"Session Snapshot Dir: {session_dir}\n"
                f"Tier 3 Staging Dir: {t3_dir}\n"
                f"Known facts: {state.user_facts}\n"
                f"Previous security feedback (fix if retrying): {state.security_feedback or 'None'}\n"
                f"Remediation Script:\n{state.ps_code}"
            ),
        )
        capture_script = _strip_markdown_fences(plan.capture_script)
        feasible = bool(plan.rollback_feasible and capture_script)
    else:
        feasible = True
        if state.rollback_tier == "servicing_reboot":
            capture_script = (
                f"$stage = '{t3_dir}'; New-Item -ItemType Directory -Force -Path $stage | Out-Null; "
                "Write-Output 'PreRepairSnapshot Tier3 staging ready'"
            )
        elif state.rollback_tier == "network_watchdog":
            capture_script = (
                f"$snap = '{session_dir}\\staged_backup'; New-Item -ItemType Directory -Force -Path $snap | Out-Null; "
                "Get-Service | Select-Object Name, Status, StartType | ConvertTo-Json | Out-File \"$snap\\services.json\""
            )
        else:
            capture_script = (
                f"$snap = '{session_dir}\\staged_backup'; New-Item -ItemType Directory -Force -Path $snap | Out-Null; "
                "Get-Service -Name Audiosrv -ErrorAction SilentlyContinue | Select-Object Name, Status, StartType | "
                "ConvertTo-Json | Out-File \"$snap\\audiosrv_pre.json\""
            )

    return {
        "rollback_feasible": feasible,
        "pre_repair_snapshot": {
            "tier": state.rollback_tier,
            "capture_script": capture_script,
            "session_dir": str(session_dir),
            "captured": False,
        },
        "ready_to_pause": False,
        "paused_node": None,
    }


async def rollback_info_security_auditor(
    state: TroubleshooterState, config: RunnableConfig
) -> Dict[str, Any]:
    """Audit the snapshot-capture script (strictly NO user_steering_notes)."""
    deps = get_deps(config)
    snap = state.pre_repair_snapshot or {}
    capture_script = str(snap.get("capture_script") or "")

    guardrail = check_script_guardrails(capture_script)
    if not guardrail.allowed:
        return {
            "rollback_info_retries": state.rollback_info_retries + 1,
            "security_verdict": "rejected",
            "security_feedback": "; ".join(guardrail.violations),
            "ready_to_pause": True,
            "paused_node": "rollback_info_security_auditor",
        }

    if deps.llm is not None and not deps.mock_mode and capture_script:
        audit_inputs = build_security_auditor_inputs(state, script=capture_script)
        try:
            decision: SecurityAuditDecision = await _invoke_structured(
                deps.llm,
                SecurityAuditDecision,
                "Audit this pre-repair snapshot capture script for harmful side effects or external exposure.",
                f"OS: {audit_inputs['os_name']}\nFacts: {audit_inputs['user_facts']}\nScript:\n{capture_script}",
            )
        except Exception as exc:
            return {
                "rollback_info_retries": state.rollback_info_retries + 1,
                "security_verdict": "rejected",
                "security_feedback": f"Snapshot security audit failed ({exc}); failing closed.",
                "ready_to_pause": True,
                "paused_node": "rollback_info_security_auditor",
            }
        if not decision.approved:
            return {
                "rollback_info_retries": state.rollback_info_retries + 1,
                "security_verdict": "rejected",
                "security_feedback": decision.feedback or "Snapshot script rejected",
                "ready_to_pause": True,
                "paused_node": "rollback_info_security_auditor",
            }

    return {
        "security_verdict": "approved",
        "security_feedback": None,
        "ready_to_pause": True,
        "paused_node": "rollback_info_security_auditor",
    }


def _collect_snapshot_artifacts(
    session_dir: Path, t3_dir: Path
) -> Dict[str, Dict[str, Any]]:
    """Verify and hash on-disk Tier 1 / Tier 3 pre-repair snapshot artifacts."""
    artifacts: Dict[str, Dict[str, Any]] = {}
    candidates: List[Path] = []
    if session_dir.is_dir():
        for path in session_dir.rglob("*"):
            if not path.is_file():
                continue
            if path.parent == session_dir and path.name in ("phase.txt", "log.txt"):
                continue
            if path.suffix.lower() == ".tmp":
                continue
            candidates.append(path)
    if t3_dir.is_dir():
        candidates.extend(p for p in t3_dir.rglob("*") if p.is_file())

    for path in candidates:
        try:
            artifacts[str(path)] = {
                "size_bytes": path.stat().st_size,
                "sha256": compute_file_sha256(path),
            }
        except OSError:
            continue
    return artifacts


async def rollback_info_runner(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Execute the pre-repair snapshot capture script and verify snapshot artifacts on disk."""
    deps = get_deps(config)
    snap = dict(state.pre_repair_snapshot or {})
    capture_script = str(snap.get("capture_script") or "")

    if not capture_script or not state.rollback_feasible:
        return {
            "rollback_feasible": False,
            "ready_to_pause": True,
            "paused_node": "rollback_info_runner",
        }

    session_dir = get_session_dir(state.thread_id, base_dir=deps.session_base_dir)
    t3_dir = get_program_data_staging_dir(state.thread_id, deps)
    executor = _get_executor(deps)
    is_real_ps = not deps.mock_mode and deps.subprocess_executor is None
    exec_capture = capture_script
    if is_real_ps:
        if "$ErrorActionPreference" not in exec_capture:
            exec_capture = f"$ErrorActionPreference = 'Stop'\n{exec_capture}"
        exec_capture = f"{exec_capture}\nif ($LASTEXITCODE -and $LASTEXITCODE -ne 0) {{ exit $LASTEXITCODE }}"

    result = await run_phase_with_watchdog(
        build_powershell_command(exec_capture),
        phase_index=1,
        total_phases=1,
        timeout=min(deps.phase_timeout, 180.0),
        script_text=exec_capture,
        session_dir=session_dir,
        update_phase_journal=False,
        subprocess_executor=executor,
    )

    if result.exit_code != 0:
        return {
            "rollback_feasible": False,
            "pre_repair_snapshot": {**snap, "captured": False, "error": result.stderr or result.reason},
            "ready_to_pause": True,
            "paused_node": "rollback_info_runner",
        }

    artifacts = _collect_snapshot_artifacts(session_dir, t3_dir)
    if is_real_ps and not artifacts:
        return {
            "rollback_feasible": False,
            "pre_repair_snapshot": {
                **snap,
                "captured": False,
                "artifacts": {},
                "error": f"Snapshot capture exited 0 but no snapshot artifacts were found on disk in {session_dir} or {t3_dir}.",
            },
            "ready_to_pause": True,
            "paused_node": "rollback_info_runner",
        }

    snap["captured"] = True
    snap["stdout"] = result.stdout
    snap["artifacts"] = artifacts
    return {
        "rollback_feasible": True,
        "pre_repair_snapshot": snap,
        "ready_to_pause": True,
        "paused_node": "rollback_info_runner",
    }


async def rollback_infeasible_approval(
    state: TroubleshooterState, config: RunnableConfig
) -> Dict[str, Any]:
    """Handle cases where pre-repair rollback is infeasible or failed security audit."""
    deps = get_deps(config)
    approved = state.proceed_without_rollback_approved
    if approved is None and deps.allow_proceed_without_rollback_in_mock:
        approved = True

    return {
        "proceed_without_rollback_approved": approved,
        "ready_to_pause": True,
        "paused_node": "rollback_infeasible_approval",
    }


async def rollback_code_generation(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Synthesize state.rollback_code from pre_repair_snapshot BEFORE remediation runs."""
    deps = get_deps(config)
    snap = state.pre_repair_snapshot or {}

    if deps.llm is not None and not deps.mock_mode:
        code = await _invoke_text(
            deps.llm,
            (
                "Generate an idempotent PowerShell rollback script that restores system state "
                "using the provided pre-repair snapshot."
            ),
            (
                f"Rollback Tier: {state.rollback_tier}\n"
                f"Snapshot: {json.dumps(snap)}\n"
                f"Previous security feedback (fix if retrying): {state.security_feedback or 'None'}\n"
                f"Remediation Script:\n{state.ps_code}"
            ),
        )
        rollback_code = _strip_markdown_fences(code)
    else:
        rollback_code = (
            "# Rollback script restoring Audiosrv state from pre-repair snapshot\n"
            "try {\n"
            "    Set-Service -Name Audiosrv -StartupType Disabled -ErrorAction SilentlyContinue\n"
            "    Stop-Service -Name Audiosrv -Force -ErrorAction SilentlyContinue\n"
            "    exit 0\n"
            "} catch {\n"
            "    exit 99\n"
            "}"
        )

    return {
        "rollback_code": rollback_code,
        "rollback_security_passed": False,
        "ready_to_pause": False,
        "paused_node": None,
    }


async def rollback_security_auditor(
    state: TroubleshooterState, config: RunnableConfig
) -> Dict[str, Any]:
    """Audit synthesized rollback_code (strictly NO user_steering_notes)."""
    deps = get_deps(config)
    rb_code = state.rollback_code or ""
    guardrail = check_script_guardrails(rb_code)
    if not guardrail.allowed or not rb_code.strip():
        return {
            "rollback_security_passed": False,
            "rollback_gen_retries": state.rollback_gen_retries + 1,
            "security_feedback": "; ".join(guardrail.violations) or "Empty rollback script",
            "ready_to_pause": True,
            "paused_node": "rollback_security_auditor",
        }

    if deps.llm is not None and not deps.mock_mode:
        audit_inputs = build_security_auditor_inputs(state, script=rb_code)
        try:
            decision: SecurityAuditDecision = await _invoke_structured(
                deps.llm,
                SecurityAuditDecision,
                "Audit this rollback script for safety, correctness, and zero unnecessary exposure.",
                f"OS: {audit_inputs['os_name']}\nFacts: {audit_inputs['user_facts']}\nRollback:\n{rb_code}",
            )
        except Exception as exc:
            return {
                "rollback_security_passed": False,
                "rollback_gen_retries": state.rollback_gen_retries + 1,
                "security_feedback": f"Rollback security audit failed ({exc}); failing closed.",
                "ready_to_pause": True,
                "paused_node": "rollback_security_auditor",
            }
        if not decision.approved:
            return {
                "rollback_security_passed": False,
                "rollback_gen_retries": state.rollback_gen_retries + 1,
                "security_feedback": decision.feedback or "Rollback script rejected",
                "ready_to_pause": True,
                "paused_node": "rollback_security_auditor",
            }

    return {
        "rollback_security_passed": True,
        "security_feedback": None,
        "ready_to_pause": True,
        "paused_node": "rollback_security_auditor",
    }


# ---------------------------------------------------------------------------
# Phased Execution, Watchdog Delegation, Rollback & Verification
# ---------------------------------------------------------------------------


async def script_completion(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Package remediation script into atomic phases and initialize PhaseJournal."""
    deps = get_deps(config)
    session_dir = get_session_dir(state.thread_id, base_dir=deps.session_base_dir)
    journal = PhaseJournal(session_dir)
    current_journal = journal.read_phase()
    if current_journal.get("status") != "REBOOT_REQUESTED":
        journal.write_phase(1, "PENDING")

    return {
        "ready_to_pause": False,
        "paused_node": None,
    }


async def script_runner(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Execute staged remediation phases under 10m watchdog and Job Object isolation."""
    # Enforce Pre-Generated Rollback Invariant
    if not (
        (state.rollback_security_passed and state.rollback_code)
        or state.proceed_without_rollback_approved is True
    ):
        return {
            "execution_output": {
                "exit_code": 99,
                "stdout": "",
                "stderr": "Blocked execution: pre-generated rollback script not validated.",
                "fatal": True,
                "retryable": False,
                "reboot_requested": False,
                "timed_out": False,
                "reason": "Pre-generated rollback invariant violated",
                "phase_index": 1,
            },
            "ready_to_pause": False,
            "paused_node": None,
        }

    deps = get_deps(config)
    ps_code = state.ps_code or ""
    session_dir = get_session_dir(state.thread_id, base_dir=deps.session_base_dir)
    journal = PhaseJournal(session_dir)
    journal_state = journal.read_phase()
    start_phase = int(journal_state.get("phase", 1)) if journal_state.get("status") == "REBOOT_REQUESTED" else 1

    executor = _get_executor(deps, apply_fault_injection=True)
    use_wrapper = deps.subprocess_executor is None and not deps.mock_mode
    phase_scripts = split_script_into_phases(
        ps_code,
        state.gen_script_phases,
        session_dir=session_dir,
        use_phase_txt_wrapper=use_wrapper,
    )
    total_phases = len(phase_scripts)

    last_result: Optional[PhaseResult] = None
    all_stdout: List[str] = []
    all_stderr: List[str] = []
    tier2_rb_output: Optional[Dict[str, Any]] = None

    for idx in range(start_phase, total_phases + 1):
        phase_script = phase_scripts[idx - 1]
        if use_wrapper:
            journal.write_phase(idx, "RUNNING")
            if "$ErrorActionPreference" not in phase_script:
                phase_script = f"$ErrorActionPreference = 'Stop'\n{phase_script}"
        result = await run_phase_with_lock_retry(
            build_powershell_command(phase_script),
            phase_index=idx,
            total_phases=total_phases,
            timeout=deps.phase_timeout,
            script_text=phase_script,
            session_dir=session_dir,
            subprocess_executor=executor,
            backoff_delays=(0.05, 0.1, 0.2, 0.4, 0.8) if deps.mock_mode else (1, 2, 4, 8, 16),
        )
        last_result = result
        if result.stdout:
            all_stdout.append(result.stdout)
        if result.stderr:
            all_stderr.append(result.stderr)

        if result.reboot_requested or result.fatal or result.retryable:
            break

        # Tier 2: In-process post-phase network/service health check & in-process rollback dispatch
        if state.rollback_tier == "network_watchdog" and result.exit_code == 0:
            ok_health, health_res, rb_out = await run_tier2_health_gate_and_rollback(
                phase_index=idx,
                total_phases=total_phases,
                rollback_code=state.rollback_code,
                timeout=min(deps.phase_timeout, 60.0),
                session_dir=session_dir,
                subprocess_executor=executor,
            )
            if not ok_health:
                tier2_rb_output = rb_out
                last_result = PhaseResult(
                    exit_code=99,
                    stdout="\n".join(all_stdout),
                    stderr=health_res.stderr or "Tier 2 post-phase network/service health gate failed.",
                    classification="fatal",
                    fatal=True,
                    reason="Tier 2 health check failed",
                    phase_index=idx,
                )
                break

    assert last_result is not None
    output_dict = last_result.model_dump()
    output_dict["stdout"] = "\n".join(all_stdout)
    if all_stderr and not output_dict.get("stderr"):
        output_dict["stderr"] = "\n".join(all_stderr)

    updates: Dict[str, Any] = {
        "execution_output": output_dict,
        "ready_to_pause": False,
        "paused_node": None,
    }
    if tier2_rb_output is not None:
        if tier2_rb_output.get("succeeded"):
            cleanup_session_staging(state.thread_id, deps)
        updates["rollback_output"] = tier2_rb_output
    return updates


async def code_output(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Inspect script_runner output and classify retry vs fatal auto_rollback vs verify."""
    out = state.execution_output or {}
    exit_code = int(out.get("exit_code", 99))
    retryable = bool(out.get("retryable", False))
    fatal = bool(out.get("fatal", False))
    reboot_requested = bool(out.get("reboot_requested", False))

    updates: Dict[str, Any] = {
        "ready_to_pause": True,
        "paused_node": "code_output",
    }
    if reboot_requested:
        return updates

    if retryable and not fatal and exit_code != 0:
        updates["script_retries"] = state.script_retries + 1
        err_text = str(out.get("stderr") or out.get("reason") or f"Exit {exit_code}")
        updates["solution_combined_feedbacks"] = [f"Pre-mutation check failed: {err_text}"]

    return updates


async def auto_rollback(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Execute pre-generated state.rollback_code (never verification_code) upon fatal failure."""
    deps = get_deps(config)
    rb_code = state.rollback_code or ""
    if not rb_code.strip():
        return {
            "rollback_exec_retries": state.rollback_exec_retries + 1,
            "rollback_output": {
                "exit_code": 99,
                "succeeded": False,
                "stderr": "No rollback_code available to execute.",
            },
            "ready_to_pause": True,
            "paused_node": "auto_rollback",
        }

    session_dir = get_session_dir(state.thread_id, base_dir=deps.session_base_dir)
    result = await run_phase_with_watchdog(
        build_powershell_command(rb_code),
        phase_index=1,
        total_phases=1,
        timeout=deps.phase_timeout,
        script_text=rb_code,
        session_dir=session_dir,
        update_phase_journal=False,
        subprocess_executor=_get_executor(deps),
    )

    succeeded = result.exit_code == 0 and not result.fatal
    if succeeded:
        cleanup_session_staging(state.thread_id, deps)

    return {
        "rollback_exec_retries": state.rollback_exec_retries + (0 if succeeded else 1),
        "rollback_output": {
            **result.model_dump(),
            "succeeded": succeeded,
        },
        "ready_to_pause": True,
        "paused_node": "auto_rollback",
    }


async def rollback_failed_report(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Compile manual recovery instructions while preserving all snapshot/staging artifacts."""
    snap = state.pre_repair_snapshot or {}
    rb_out = state.rollback_output or {}
    session_dir = snap.get("session_dir", "")

    manual_steps = [
        f"Rollback script failed after {state.rollback_exec_retries} attempt(s).",
        f"Snapshot artifacts preserved under: {session_dir}" if session_dir else "Snapshot preserved on disk.",
        f"Last error: {rb_out.get('stderr') or rb_out.get('reason') or 'Unknown rollback error'}",
    ]

    return {
        "problem_resolved": False,
        "feedback_by_user": "\n".join(manual_steps),
        "ready_to_pause": True,
        "paused_node": "rollback_failed_report",
    }


# ---------------------------------------------------------------------------
# Sequential Verification Nodes (verification_runner -> verification_human_approval)
# ---------------------------------------------------------------------------


async def verification_code_gen(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Generate a verification script to confirm the problem is resolved."""
    deps = get_deps(config)
    if deps.llm is not None and not deps.mock_mode:
        plan: VerificationPlan = await _invoke_structured(
            deps.llm,
            VerificationPlan,
            "Generate a read-only PowerShell verification script returning exit 0 when fixed, non-zero otherwise.",
            f"Problem: {state.exact_problem}\n"
            f"Solution applied: {state.current_solution}\n"
            f"Previous security feedback (fix if retrying): {state.security_feedback or 'None'}",
        )
        can_verify = plan.can_verify_using_code
        verif_code = _strip_markdown_fences(plan.verification_code)
    else:
        can_verify = True
        verif_code = (
            "$svc = Get-Service -Name Audiosrv -ErrorAction SilentlyContinue\n"
            "if ($svc -and $svc.Status -eq 'Running') { exit 0 } else { exit 1 }"
        )

    return {
        "can_verify_using_code": can_verify,
        "verification_code": verif_code,
        "ready_to_pause": False,
        "paused_node": None,
    }


async def verification_security_auditor(
    state: TroubleshooterState, config: RunnableConfig
) -> Dict[str, Any]:
    """Audit verification_code (strictly NO user_steering_notes)."""
    deps = get_deps(config)
    verif_code = state.verification_code or ""
    guardrail = check_script_guardrails(verif_code)
    if not guardrail.allowed:
        return {
            "verif_retries": state.verif_retries + 1,
            "security_verdict": "rejected",
            "security_feedback": "; ".join(guardrail.violations),
            "ready_to_pause": True,
            "paused_node": "verification_security_auditor",
        }

    if deps.llm is not None and not deps.mock_mode and verif_code.strip():
        audit_inputs = build_security_auditor_inputs(state, script=verif_code)
        try:
            decision: SecurityAuditDecision = await _invoke_structured(
                deps.llm,
                SecurityAuditDecision,
                "Audit this read-only verification script for safety.",
                f"OS: {audit_inputs['os_name']}\nFacts: {audit_inputs['user_facts']}\nScript:\n{verif_code}",
            )
        except Exception as exc:
            return {
                "verif_retries": state.verif_retries + 1,
                "security_verdict": "rejected",
                "security_feedback": f"Verification security audit failed ({exc}); failing closed.",
                "ready_to_pause": True,
                "paused_node": "verification_security_auditor",
            }
        if not decision.approved:
            return {
                "verif_retries": state.verif_retries + 1,
                "security_verdict": "rejected",
                "security_feedback": decision.feedback or "Verification script rejected",
                "ready_to_pause": True,
                "paused_node": "verification_security_auditor",
            }

    return {
        "security_verdict": "approved",
        "security_feedback": None,
        "ready_to_pause": True,
        "paused_node": "verification_security_auditor",
    }


async def verification_runner(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Run verification_code sequentially under watchdog BEFORE verification_human_approval."""
    deps = get_deps(config)
    verif_code = state.verification_code or ""
    if not state.can_verify_using_code or not verif_code.strip():
        return {
            "verification_output": {"exit_code": 0, "stdout": "Manual verification required.", "stderr": ""},
            "ready_to_pause": False,
            "paused_node": None,
        }

    session_dir = get_session_dir(state.thread_id, base_dir=deps.session_base_dir)
    result = await run_phase_with_watchdog(
        build_powershell_command(verif_code),
        phase_index=1,
        total_phases=1,
        timeout=min(deps.phase_timeout, 120.0),
        script_text=verif_code,
        session_dir=session_dir,
        update_phase_journal=False,
        subprocess_executor=_get_executor(deps),
    )

    return {
        "verification_output": result.model_dump(),
        "ready_to_pause": False,
        "paused_node": None,
    }


async def verification_output(state: TroubleshooterState, config: RunnableConfig) -> Dict[str, Any]:
    """Evaluate verification_output prior to human confirmation."""
    out = state.verification_output or {}
    resolved = int(out.get("exit_code", 1)) == 0 and not bool(out.get("fatal", False))
    return {
        "problem_resolved": resolved,
        "ready_to_pause": True,
        "paused_node": "verification_output",
    }


async def verification_human_approval(
    state: TroubleshooterState, config: RunnableConfig
) -> Dict[str, Any]:
    """Finalize issue resolution or loop back to hypothesis_generation if not solved."""
    deps = get_deps(config)
    approved = state.approved_by_user
    if approved is None and deps.auto_approve_verification:
        approved = bool(state.problem_resolved)

    if approved is True:
        cleanup_session_staging(state.thread_id, deps)
        return {
            "approved_by_user": True,
            "problem_resolved": True,
            "hypothesis_phase": HypothesisPhase.EVALUATED,
            "ready_to_pause": False,
            "paused_node": None,
        }

    if approved is False:
        return {
            "approved_by_user": False,
            "problem_resolved": False,
            "hypothesis_phase": HypothesisPhase.HYPOTHESIS_REJECTED,
            "ready_to_pause": True,
            "paused_node": "verification_human_approval",
        }

    return {
        "ready_to_pause": True,
        "paused_node": "verification_human_approval",
    }
