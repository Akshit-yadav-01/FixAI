"""Closed-loop LangGraph diagnostic workflow with AsyncSqliteSaver checkpoints."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, List, Optional, Union

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from backend import nodes
from backend.db import DatabaseManager, get_default_db_path
from backend.state import Evidence, HypothesisPhase, TroubleshooterState


# ---------------------------------------------------------------------------
# Evidence SubGraph (Evidence_SubGraph)
# ---------------------------------------------------------------------------


def route_evidence_security(state: Evidence) -> str:
    """Skip execution if evidence code failed static/LLM security checks."""
    if state.security_issues:
        return "evidence_output_to_llm"
    return "run_evidence_code"


def build_evidence_subgraph():
    """Build and compile the read-only Evidence collection subgraph."""
    sub = StateGraph(Evidence)
    sub.add_node("generate_evidence_code", nodes.generate_evidence_code)
    sub.add_node("security_issues_evidence", nodes.security_issues_evidence)
    sub.add_node("run_evidence_code", nodes.run_evidence_code)
    sub.add_node("evidence_output_to_llm", nodes.evidence_output_to_llm)

    sub.add_edge(START, "generate_evidence_code")
    sub.add_edge("generate_evidence_code", "security_issues_evidence")
    sub.add_conditional_edges(
        "security_issues_evidence",
        route_evidence_security,
        {
            "run_evidence_code": "run_evidence_code",
            "evidence_output_to_llm": "evidence_output_to_llm",
        },
    )
    sub.add_edge("run_evidence_code", "evidence_output_to_llm")
    sub.add_edge("evidence_output_to_llm", END)
    return sub.compile()


compiled_evidence_subgraph = build_evidence_subgraph()


async def Evidence_SubGraph(state: Evidence, config: RunnableConfig) -> dict:
    """Run one Evidence_SubGraph branch and return its completed Evidence to TroubleshooterState."""
    final = await compiled_evidence_subgraph.ainvoke(state, config=config)
    ev_obj = Evidence(**final) if isinstance(final, dict) else final
    return {
        "collected_evidence": [ev_obj],
        "ready_to_pause": bool(ev_obj.ready_to_pause),
        "paused_node": "evidence_output_to_llm",
    }


# ---------------------------------------------------------------------------
# Conditional Routing Functions
# ---------------------------------------------------------------------------


def _pending_evidence_tasks(state: TroubleshooterState) -> List[str]:
    """Return tasks in evidence_required that do not yet have a collected Evidence entry."""
    remaining_counts: dict[str, int] = {}
    for ev in state.collected_evidence:
        remaining_counts[ev.task] = remaining_counts.get(ev.task, 0) + 1

    pending: List[str] = []
    for task in state.evidence_required:
        if remaining_counts.get(task, 0) > 0:
            remaining_counts[task] -= 1
        else:
            pending.append(task)
    return pending


def _steering_override(state: TroubleshooterState) -> Optional[str]:
    """Honor reject_current_hypothesis / reject_current_solution steering at pause points."""
    if state.hypothesis_phase == HypothesisPhase.HYPOTHESIS_REJECTED:
        return "hypothesis_generation"
    if state.hypothesis_phase == HypothesisPhase.TO_SOLUTION_NODE:
        return "solution_generation"
    return None


def init_to_web_evid(state: TroubleshooterState) -> Union[str, List[Send]]:
    """Fan out bounded (max 3) Evidence_SubGraph and optional Tavily web_search tasks.

    When web_search_enabled is False (or search_queries empty), web_search branches
    are bypassed cleanly. If evidence_required is also empty, routes directly to
    hypothesis_generation.
    """
    sends: List[Send] = []
    pending_tasks = _pending_evidence_tasks(state)
    batch = pending_tasks[: nodes.MAX_EVIDENCE_CONCURRENCY]
    base_idx = len(state.collected_evidence)

    for offset, task in enumerate(batch):
        sends.append(
            Send(
                "Evidence_SubGraph",
                Evidence(parallel_chain_id=f"ev-{base_idx + offset}", task=task, code=""),
            )
        )

    if state.web_search_enabled and state.search_queries:
        searched = {w.query for w in state.web_search_results}
        for idx, query in enumerate(state.search_queries):
            if query in searched:
                continue
            sends.append(
                Send(
                    "web_search",
                    {
                        "parallel_search_id": f"ws-{idx}",
                        "query": query,
                        "web_search_enabled": True,
                    },
                )
            )

    if not sends:
        return "hypothesis_generation"
    return sends


def route_after_hypothesis(state: TroubleshooterState) -> Union[str, List[Send]]:
    """Route from hypothesis_generation to extra evidence gathering, retry, or solution."""
    if state.hypothesis_phase == HypothesisPhase.INFO_GATHERING:
        return init_to_web_evid(state)
    if state.hypothesis_phase == HypothesisPhase.HYPOTHESIS_REJECTED:
        return "hypothesis_generation"
    if state.paused_node == "hypothesis_limit_hit":
        max_tries = nodes.BASE_MAX_HYPOTHESIS_TRIES + state.max_hypothesis_tries_increase
        if state.hypothesis_tries < max_tries:
            return "hypothesis_generation"
        return END
    return "solution_generation"


def route_after_solution(state: TroubleshooterState) -> str:
    """Honor steering overrides after solution_generation pause, else proceed to script."""
    override = _steering_override(state)
    if override is not None:
        return override
    return "script_generation"


def route_after_security_auditor(state: TroubleshooterState) -> str:
    """Route remediation audit pass -> rollback prep, or retry script/solution."""
    override = _steering_override(state)
    if override is not None:
        return override
    if state.security_verdict == "approved":
        return "rollback_info_collector"
    if state.security_retries < nodes.MAX_SECURITY_RETRIES:
        return "script_generation"
    return "solution_generation"


def route_after_rollback_info_security(state: TroubleshooterState) -> str:
    """Route snapshot script audit pass -> runner, or retry/infeasible prompt."""
    override = _steering_override(state)
    if override is not None:
        return override
    if state.security_verdict == "approved":
        return "rollback_info_runner"
    if state.rollback_info_retries < nodes.MAX_ROLLBACK_INFO_RETRIES:
        return "rollback_info_collector"
    return "rollback_infeasible_approval"


def route_after_rollback_info_runner(state: TroubleshooterState) -> str:
    """Route captured snapshot -> rollback code synthesis or infeasible approval."""
    override = _steering_override(state)
    if override is not None:
        return override
    if state.rollback_feasible:
        return "rollback_code_generation"
    return "rollback_infeasible_approval"


def route_after_rollback_infeasible(state: TroubleshooterState) -> str:
    """Proceed without rollback if approved; retry solution if feasible, else stop cleanly."""
    if state.hypothesis_phase == HypothesisPhase.HYPOTHESIS_REJECTED:
        return "hypothesis_generation"
    if state.proceed_without_rollback_approved is True:
        return "script_completion"
    rollback_declines = sum(
        1
        for fb in (state.solution_combined_feedbacks or [])
        if "without a valid automatic rollback" in fb.lower()
    )
    if rollback_declines >= 2:
        return END
    override = _steering_override(state)
    if override is not None:
        return override
    return "solution_generation"


def route_after_rollback_security(state: TroubleshooterState) -> str:
    """Enforce pre-generated rollback validation before remediation script execution."""
    override = _steering_override(state)
    if override is not None:
        return override
    if state.rollback_security_passed:
        return "script_completion"
    if state.rollback_gen_retries < nodes.MAX_ROLLBACK_GEN_RETRIES:
        return "rollback_code_generation"
    return "rollback_infeasible_approval"


def route_after_code_output(state: TroubleshooterState) -> str:
    """Classify remediation exit code: verify, retry pre-mutation, or auto_rollback."""
    out = state.execution_output or {}
    if out.get("reboot_requested"):
        return END

    rb_out = state.rollback_output or {}
    if rb_out.get("in_process_watchdog"):
        if rb_out.get("succeeded"):
            return END
        if state.rollback_exec_retries < nodes.MAX_ROLLBACK_EXEC_RETRIES:
            return "auto_rollback"
        return "rollback_failed_report"

    override = _steering_override(state)
    exit_code = int(out.get("exit_code", 99))
    fatal = bool(out.get("fatal", False))
    retryable = bool(out.get("retryable", False))

    if exit_code == 0 and not fatal:
        if override is not None:
            return override
        return "verification_code_gen"

    if retryable and not fatal and state.script_retries <= nodes.MAX_SCRIPT_RETRIES:
        if override is not None:
            return override
        return "script_generation"

    if state.proceed_without_rollback_approved is True and not state.rollback_code:
        return END

    return "auto_rollback"


def route_after_auto_rollback(state: TroubleshooterState) -> str:
    """Route rollback completion to END or retry up to cap before manual failure report."""
    rb_out = state.rollback_output or {}
    if rb_out.get("succeeded"):
        return END
    if state.rollback_exec_retries < nodes.MAX_ROLLBACK_EXEC_RETRIES:
        return "auto_rollback"
    return "rollback_failed_report"


def route_after_verification_security(state: TroubleshooterState) -> str:
    """Route approved verification scripts to sequential verification_runner."""
    override = _steering_override(state)
    if override is not None:
        return override
    if state.security_verdict == "approved":
        return "verification_runner"
    if state.verif_retries < nodes.MAX_VERIF_RETRIES:
        return "verification_code_gen"
    return "verification_human_approval"


def route_after_verification_human_approval(state: TroubleshooterState) -> str:
    """End on approval (or pending wait), or loop back to hypothesis_generation if broken."""
    override = _steering_override(state)
    if override is not None:
        return override
    if state.approved_by_user is False:
        return "hypothesis_generation"
    return END


# ---------------------------------------------------------------------------
# Main Workflow Assembly
# ---------------------------------------------------------------------------


def build_troubleshooter_graph(checkpointer: Any = None):
    """Build and compile the closed-loop FixAI TroubleshooterState workflow."""
    workflow = StateGraph(TroubleshooterState)

    workflow.add_node("intake", nodes.intake)
    workflow.add_node("initiator", nodes.initiator)
    workflow.add_node("Evidence_SubGraph", Evidence_SubGraph)
    workflow.add_node("web_search", nodes.web_search)
    workflow.add_node("hypothesis_generation", nodes.hypothesis_generation)
    workflow.add_node("solution_generation", nodes.solution_generation)
    workflow.add_node("script_generation", nodes.script_generation)
    workflow.add_node("security_auditor", nodes.security_auditor)

    workflow.add_node("rollback_info_collector", nodes.rollback_info_collector)
    workflow.add_node("rollback_info_security_auditor", nodes.rollback_info_security_auditor)
    workflow.add_node("rollback_info_runner", nodes.rollback_info_runner)
    workflow.add_node("rollback_infeasible_approval", nodes.rollback_infeasible_approval)
    workflow.add_node("rollback_code_generation", nodes.rollback_code_generation)
    workflow.add_node("rollback_security_auditor", nodes.rollback_security_auditor)

    workflow.add_node("script_completion", nodes.script_completion)
    workflow.add_node("script_runner", nodes.script_runner)
    workflow.add_node("code_output", nodes.code_output)
    workflow.add_node("auto_rollback", nodes.auto_rollback)
    workflow.add_node("rollback_failed_report", nodes.rollback_failed_report)

    workflow.add_node("verification_code_gen", nodes.verification_code_gen)
    workflow.add_node("verification_security_auditor", nodes.verification_security_auditor)
    workflow.add_node("verification_runner", nodes.verification_runner)
    workflow.add_node("verification_output", nodes.verification_output)
    workflow.add_node("verification_human_approval", nodes.verification_human_approval)

    workflow.add_edge(START, "intake")
    workflow.add_edge("intake", "initiator")
    workflow.add_conditional_edges("initiator", init_to_web_evid)
    workflow.add_edge("Evidence_SubGraph", "hypothesis_generation")
    workflow.add_edge("web_search", "hypothesis_generation")
    workflow.add_conditional_edges("hypothesis_generation", route_after_hypothesis)

    workflow.add_conditional_edges(
        "solution_generation",
        route_after_solution,
        {
            "hypothesis_generation": "hypothesis_generation",
            "solution_generation": "solution_generation",
            "script_generation": "script_generation",
        },
    )
    workflow.add_edge("script_generation", "security_auditor")
    workflow.add_conditional_edges(
        "security_auditor",
        route_after_security_auditor,
        {
            "hypothesis_generation": "hypothesis_generation",
            "rollback_info_collector": "rollback_info_collector",
            "script_generation": "script_generation",
            "solution_generation": "solution_generation",
        },
    )

    workflow.add_edge("rollback_info_collector", "rollback_info_security_auditor")
    workflow.add_conditional_edges(
        "rollback_info_security_auditor",
        route_after_rollback_info_security,
        {
            "hypothesis_generation": "hypothesis_generation",
            "solution_generation": "solution_generation",
            "rollback_info_runner": "rollback_info_runner",
            "rollback_info_collector": "rollback_info_collector",
            "rollback_infeasible_approval": "rollback_infeasible_approval",
        },
    )
    workflow.add_conditional_edges(
        "rollback_info_runner",
        route_after_rollback_info_runner,
        {
            "hypothesis_generation": "hypothesis_generation",
            "solution_generation": "solution_generation",
            "rollback_code_generation": "rollback_code_generation",
            "rollback_infeasible_approval": "rollback_infeasible_approval",
        },
    )
    workflow.add_conditional_edges(
        "rollback_infeasible_approval",
        route_after_rollback_infeasible,
        {
            "hypothesis_generation": "hypothesis_generation",
            "script_completion": "script_completion",
            "solution_generation": "solution_generation",
            END: END,
        },
    )
    workflow.add_edge("rollback_code_generation", "rollback_security_auditor")
    workflow.add_conditional_edges(
        "rollback_security_auditor",
        route_after_rollback_security,
        {
            "hypothesis_generation": "hypothesis_generation",
            "solution_generation": "solution_generation",
            "script_completion": "script_completion",
            "rollback_code_generation": "rollback_code_generation",
            "rollback_infeasible_approval": "rollback_infeasible_approval",
        },
    )

    workflow.add_edge("script_completion", "script_runner")
    workflow.add_edge("script_runner", "code_output")
    workflow.add_conditional_edges(
        "code_output",
        route_after_code_output,
        {
            "hypothesis_generation": "hypothesis_generation",
            "solution_generation": "solution_generation",
            "verification_code_gen": "verification_code_gen",
            "script_generation": "script_generation",
            "auto_rollback": "auto_rollback",
            "rollback_failed_report": "rollback_failed_report",
            END: END,
        },
    )
    workflow.add_conditional_edges(
        "auto_rollback",
        route_after_auto_rollback,
        {
            "auto_rollback": "auto_rollback",
            "rollback_failed_report": "rollback_failed_report",
            END: END,
        },
    )
    workflow.add_edge("rollback_failed_report", END)

    # Sequential verification: verification_runner -> verification_output -> verification_human_approval
    workflow.add_edge("verification_code_gen", "verification_security_auditor")
    workflow.add_conditional_edges(
        "verification_security_auditor",
        route_after_verification_security,
        {
            "hypothesis_generation": "hypothesis_generation",
            "solution_generation": "solution_generation",
            "verification_runner": "verification_runner",
            "verification_code_gen": "verification_code_gen",
            "verification_human_approval": "verification_human_approval",
        },
    )
    workflow.add_edge("verification_runner", "verification_output")
    workflow.add_edge("verification_output", "verification_human_approval")
    workflow.add_conditional_edges(
        "verification_human_approval",
        route_after_verification_human_approval,
        {
            "hypothesis_generation": "hypothesis_generation",
            "solution_generation": "solution_generation",
            END: END,
        },
    )

    return workflow.compile(checkpointer=checkpointer)


@asynccontextmanager
async def open_checkpointer(db_path: Optional[Path] = None) -> AsyncIterator[AsyncSqliteSaver]:
    """Open AsyncSqliteSaver backed by WAL-mode fixai.db."""
    resolved = Path(db_path) if db_path is not None else get_default_db_path()
    DatabaseManager(resolved).initialize()
    async with AsyncSqliteSaver.from_conn_string(str(resolved)) as checkpointer:
        await checkpointer.conn.execute("PRAGMA busy_timeout=5000;")
        await checkpointer.conn.execute("PRAGMA synchronous=FULL;")
        yield checkpointer
