"""Unified LangGraph state schema and conversation steering delta mapping for FixAI."""

from enum import Enum
import operator
from typing import Annotated, Any, Dict, List, Optional

from pydantic import BaseModel, Field


def _last_value(_prev: Any, new: Any) -> Any:
    """Reducer allowing concurrent parallel workers in one superstep to update a scalar key."""
    return new


class HypothesisPhase(str, Enum):
    """Lifecycle phase of diagnostic hypothesis and solution routing."""

    INITIAL = "initial"
    INFO_GATHERING = "info_gathering"
    GENERATED = "generated"
    HYPOTHESIS_REJECTED = "hypothesis_rejected"
    TO_SOLUTION_NODE = "To_solution_node"
    EVALUATED = "evaluated"


class Evidence(BaseModel):
    """Single parallel diagnostic evidence collection unit."""

    parallel_chain_id: str
    task: str
    code: str
    security_issues: Optional[str] = None
    stdout_or_stderr: str = ""
    code_summary: str = ""
    result_summary: str = ""
    to_include_result: bool = True
    ready_to_pause: bool = False


class WebSearch(BaseModel):
    """Single parallel web search query and result payload."""

    parallel_search_id: str
    query: str
    result: Optional[str] = None


class TroubleshooterState(BaseModel):
    """Canonical LangGraph state shared across all FixAI diagnostic nodes."""

    # Session identity
    thread_id: str
    user_message: str = ""
    exact_problem: Optional[str] = None
    os_name: str = "Windows"

    # Execution & Safe-Stop Control (stop_requested tracked out-of-band via runner.py asyncio.Event)
    ready_to_pause: Annotated[bool, _last_value] = False
    paused_node: Annotated[Optional[str], _last_value] = None

    # Web Search Subsystem
    web_search_enabled: bool = True
    search_queries: List[str] = Field(default_factory=list)
    web_search_results: Annotated[List[WebSearch], operator.add] = Field(default_factory=list)

    # Diagnostic Evidence & Hypotheses
    evidence_required: List[str] = Field(default_factory=list)
    collected_evidence: Annotated[List[Evidence], operator.add] = Field(default_factory=list)
    current_hypothesis: Optional[str] = None
    hypothesis_history: Annotated[List[Dict[str, Any]], operator.add] = Field(default_factory=list)
    hypothesis_phase: HypothesisPhase = HypothesisPhase.INITIAL

    # Bounded Retry Counters
    hypothesis_tries: int = 0
    script_retries: int = 0
    security_retries: int = 0
    rollback_info_retries: int = 0
    rollback_gen_retries: int = 0
    rollback_exec_retries: int = 0
    verif_retries: int = 0

    # Remediation Script & Execution Phasing
    current_solution: Optional[str] = None
    solution_history: Annotated[List[Dict[str, Any]], operator.add] = Field(default_factory=list)
    solution_combined_feedbacks: Annotated[List[str], operator.add] = Field(default_factory=list)
    gen_script_phases: List[str] = Field(default_factory=list)
    ps_code: Optional[str] = None
    execution_output: Optional[Dict[str, Any]] = None

    # Pre-Generated Rollback & Tier Classification
    rollback_tier: str = "surgical"  # "surgical" | "network_watchdog" | "servicing_reboot"
    pre_repair_snapshot: Optional[Dict[str, Any]] = None
    rollback_feasible: bool = True
    proceed_without_rollback_approved: Optional[bool] = None
    rollback_code: Optional[str] = None
    rollback_security_passed: bool = False
    rollback_output: Optional[Dict[str, Any]] = None

    # Security Audit
    security_verdict: Optional[str] = None
    security_feedback: Optional[str] = None

    # Verification Phase
    can_verify_using_code: bool = True
    verification_code: Optional[str] = None
    verification_output: Optional[Dict[str, Any]] = None
    problem_resolved: bool = False
    approved_by_user: Optional[bool] = None
    feedback_by_user: Optional[str] = None

    # Steering vs. Facts Security Invariant
    user_suggested_hypotheses: Annotated[List[str], operator.add] = Field(default_factory=list)
    user_suggested_solutions: Annotated[List[str], operator.add] = Field(default_factory=list)
    # All user chat steering; NEVER sent to security_auditor
    user_steering_notes: Annotated[List[str], operator.add] = Field(default_factory=list)
    # Populated strictly by intake OS queries; sent to ALL nodes
    user_facts: Annotated[List[str], operator.add] = Field(default_factory=list)

    # Dynamic Limit Extensions
    max_hypothesis_tries_increase: int = 0


class ConversationDelta(BaseModel):
    """Structured changes extracted from user conversation."""

    reject_current_solution: bool = False
    reject_current_hypothesis: bool = False
    reject_reason: Optional[str] = None

    suggested_hypotheses: List[str] = Field(default_factory=list)
    suggested_solutions: List[str] = Field(default_factory=list)

    # Subjective preferences and user-provided assertions (NEVER sent to security auditor)
    steering_notes: Optional[str] = None

    decision: Optional[str] = None  # "approved" | "rejected"
    decision_reason: Optional[str] = None
    proceed_without_rollback_approved: Optional[bool] = None
    increase_max_hypothesis_tries: Optional[int] = None


def delta_to_state_patch(delta: ConversationDelta) -> Dict[str, Any]:
    """Convert a ConversationDelta into a LangGraph state update dictionary.

    Never writes to `user_facts`, preserving the steering vs. objective facts invariant.
    """
    patch: Dict[str, Any] = {}
    if delta.reject_current_solution:
        patch["hypothesis_phase"] = HypothesisPhase.TO_SOLUTION_NODE
        if delta.reject_reason:
            patch["solution_combined_feedbacks"] = [delta.reject_reason]

    if delta.reject_current_hypothesis:
        patch["hypothesis_phase"] = HypothesisPhase.HYPOTHESIS_REJECTED

    if delta.suggested_hypotheses:
        patch["user_suggested_hypotheses"] = delta.suggested_hypotheses

    if delta.suggested_solutions:
        patch["user_suggested_solutions"] = delta.suggested_solutions

    if delta.steering_notes:
        patch["user_steering_notes"] = [delta.steering_notes]

    if delta.decision == "approved":
        patch["approved_by_user"] = True
    elif delta.decision == "rejected":
        patch["approved_by_user"] = False
        if delta.decision_reason:
            patch["feedback_by_user"] = delta.decision_reason

    if delta.proceed_without_rollback_approved is not None:
        patch["proceed_without_rollback_approved"] = delta.proceed_without_rollback_approved

    if delta.increase_max_hypothesis_tries:
        patch["max_hypothesis_tries_increase"] = delta.increase_max_hypothesis_tries

    return patch


def build_security_auditor_inputs(
    state: TroubleshooterState,
    script: Optional[str] = None,
) -> Dict[str, Any]:
    """Build sanitized input context for security auditor nodes.

    Strictly excludes subjective steering fields (`user_steering_notes`,
    `user_suggested_hypotheses`, `user_suggested_solutions`) while preserving
    objective `user_facts` and target script/OS metadata.
    """
    return {
        "os_name": state.os_name,
        "script": script if script is not None else state.ps_code,
        "user_facts": list(state.user_facts),
        "rollback_tier": state.rollback_tier,
    }
