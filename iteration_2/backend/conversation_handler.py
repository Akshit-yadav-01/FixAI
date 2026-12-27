"""Single-pass conversation steering handler and ConversationDelta extractor."""

import json
import re
from typing import Any, Dict, List, Optional

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from backend.db import DatabaseManager
from backend.llm_factory import invoke_structured_json
from backend.state import ConversationDelta


class ConversationTurnOutput(BaseModel):
    """Single-pass output combining conversational reply and structured state delta."""

    reply_text: str
    proposed_delta: ConversationDelta = Field(default_factory=ConversationDelta)
    proposed_changes_summary: List[str] = Field(default_factory=list)


class PreDiagnosticChatOutput(BaseModel):
    """Conversational intake output before autonomous troubleshooting starts."""

    reply_text: str
    problem_defined: bool = False
    refined_problem: Optional[str] = None


def build_compact_state_context(state_values: Dict[str, Any]) -> Dict[str, Any]:
    """Extract a compact TroubleshooterState summary for single-pass conversation context."""
    evidence_items = state_values.get("collected_evidence") or []
    evidence_summaries: List[str] = []
    for item in evidence_items:
        if isinstance(item, dict):
            if item.get("to_include_result", True):
                summary = item.get("result_summary") or item.get("stdout_or_stderr") or item.get("task", "")
                if summary:
                    evidence_summaries.append(f"{item.get('task', 'Check')}: {summary}")
        else:
            if getattr(item, "to_include_result", True):
                summary = getattr(item, "result_summary", "") or getattr(item, "stdout_or_stderr", "")
                if summary:
                    evidence_summaries.append(f"{getattr(item, 'task', 'Check')}: {summary}")

    return {
        "exact_problem": state_values.get("exact_problem") or state_values.get("user_message") or "",
        "current_hypothesis": state_values.get("current_hypothesis"),
        "current_solution": state_values.get("current_solution"),
        "paused_node": state_values.get("paused_node"),
        "problem_resolved": bool(state_values.get("problem_resolved", False)),
        "user_facts": list(state_values.get("user_facts") or []),
        "evidence_summaries": evidence_summaries[:8],
    }


def summarize_delta(delta: ConversationDelta) -> List[str]:
    """Generate human-readable bullet items for the UI Proposed Changes card."""
    bullets: List[str] = []
    if delta.reject_current_hypothesis:
        bullets.append("Reject current hypothesis and re-evaluate root cause")
    if delta.reject_current_solution:
        reason = f" ({delta.reject_reason})" if delta.reject_reason else ""
        bullets.append(f"Skip/reject current repair plan{reason}")
    for hyp in delta.suggested_hypotheses:
        bullets.append(f"Consider hypothesis: {hyp}")
    for sol in delta.suggested_solutions:
        bullets.append(f"Queue solution: {sol}")
    if delta.steering_notes:
        bullets.append(f"Steering note: {delta.steering_notes}")
    if delta.decision == "approved":
        bullets.append("Approve current prompt/step")
    elif delta.decision == "rejected":
        bullets.append(f"Mark as unresolved ({delta.decision_reason or 'needs retry'})")
    if delta.increase_max_hypothesis_tries:
        bullets.append(f"Increase hypothesis retry limit by {delta.increase_max_hypothesis_tries}")
    return bullets


def _extract_mock_delta(user_text: str) -> ConversationTurnOutput:
    """Deterministic steering extractor used in mock/offline-test mode without an LLM."""
    text = user_text.strip()
    lower = text.lower()

    reject_solution = any(
        kw in lower for kw in ("don't", "do not", "skip", "reject", "avoid", "instead")
    )
    reject_hypothesis = "wrong hypothesis" in lower or "not the cause" in lower

    suggested_solutions: List[str] = []
    suggested_hypotheses: List[str] = []

    try_match = re.search(r"(?i)\b(?:try|queue|run|use)\s+(.+)", text)
    if try_match:
        suggested_solutions.append(try_match.group(1).strip().rstrip("."))

    hyp_match = re.search(r"(?i)\b(?:maybe|check if|could be)\s+(.+)", text)
    if hyp_match:
        suggested_hypotheses.append(hyp_match.group(1).strip().rstrip("."))

    decision: Optional[str] = None
    if lower in ("yes", "y", "approve", "approved", "solved"):
        decision = "approved"
    elif lower in ("no", "still broken", "not solved"):
        decision = "rejected"

    delta = ConversationDelta(
        reject_current_solution=reject_solution,
        reject_current_hypothesis=reject_hypothesis,
        reject_reason=text if reject_solution else None,
        suggested_hypotheses=suggested_hypotheses,
        suggested_solutions=suggested_solutions,
        steering_notes=text if decision is None else None,
        decision=decision,
        decision_reason=text if decision == "rejected" else None,
    )
    bullets = summarize_delta(delta)
    if bullets:
        reply = "Understood. Proposed updates: " + "; ".join(bullets)
    else:
        reply = "Noted. I have recorded your steering guidance for the next step."
    return ConversationTurnOutput(
        reply_text=reply,
        proposed_delta=delta,
        proposed_changes_summary=bullets,
    )


class ConversationHandler:
    """Handles user steering chat in a single LLM pass and stages ConversationDelta."""

    def __init__(
        self,
        llm: Any = None,
        db_manager: Optional[DatabaseManager] = None,
        *,
        mock_mode: bool = False,
    ) -> None:
        self.llm = llm
        self.db_manager = db_manager
        self.mock_mode = mock_mode

    def _next_turn_index(self, thread_id: str) -> int:
        if self.db_manager is None:
            return 0
        history = self.db_manager.get_conversation_log(thread_id)
        return len(history)

    def _recent_turns(self, thread_id: str, limit: int = 6) -> List[Dict[str, Any]]:
        if self.db_manager is None:
            return []
        history = self.db_manager.get_conversation_log(thread_id)
        return [
            {"role": item["role"], "content": item["content"]}
            for item in history[-limit:]
        ]

    def _persist_turn_and_delta(
        self,
        thread_id: str,
        user_text: str,
        turn_output: ConversationTurnOutput,
    ) -> None:
        if self.db_manager is None:
            return
        turn_idx = self._next_turn_index(thread_id)
        self.db_manager.append_conversation_turn(thread_id, "user", user_text, turn_idx)
        self.db_manager.append_conversation_turn(
            thread_id, "agent", turn_output.reply_text, turn_idx + 1
        )
        self.db_manager.save_conversation_delta(
            thread_id, turn_output.proposed_delta.model_dump_json()
        )

    def get_uncommitted_delta(self, thread_id: str) -> Optional[ConversationDelta]:
        """Load the staged ConversationDelta from SQLite if present."""
        if self.db_manager is None:
            return None
        raw = self.db_manager.get_conversation_delta(thread_id)
        if not raw:
            return None
        return ConversationDelta.model_validate_json(raw)

    async def handle_yes_reply(self, thread_id: str, question_id: str = "") -> ConversationTurnOutput:
        """Bypass LLM for instant quick-reply approval."""
        if question_id == "rollback_infeasible":
            delta = ConversationDelta(proceed_without_rollback_approved=True)
            reply = "Confirmed. Proceeding without an automated rollback script."
        elif question_id == "hypothesis_limit_hit":
            delta = ConversationDelta(increase_max_hypothesis_tries=2)
            reply = "Confirmed. Extending hypothesis retry limit by 2."
        else:
            delta = ConversationDelta(decision="approved")
            reply = "Confirmed. Proceeding with the approved action."

        output = ConversationTurnOutput(
            reply_text=reply,
            proposed_delta=delta,
            proposed_changes_summary=summarize_delta(delta),
        )
        self._persist_turn_and_delta(thread_id, f"Yes ({question_id})" if question_id else "Yes", output)
        return output

    async def handle_no_reply(
        self, thread_id: str, question_id: str = "", reason: str = ""
    ) -> ConversationTurnOutput:
        """Bypass LLM for instant quick-reply rejection."""
        if question_id == "rollback_infeasible":
            feedback = reason.strip() or (
                "User declined to proceed without a valid automatic rollback. "
                "If feasible, propose an alternative solution that can capture a reliable "
                "pre-repair snapshot (registry/file/service baseline) and rollback script before execution. "
                "If no rollback-capable solution exists for this issue, explain cleanly rather than repeating."
            )
            delta = ConversationDelta(
                proceed_without_rollback_approved=False,
                reject_current_solution=True,
                reject_reason=feedback,
            )
            reply = "Declined. Checking if an alternative solution with automatic rollback is feasible."
        else:
            delta = ConversationDelta(
                decision="rejected",
                decision_reason=reason or "User declined prompt",
            )
            reply = "Understood. Adjusting the plan."

        output = ConversationTurnOutput(
            reply_text=reply,
            proposed_delta=delta,
            proposed_changes_summary=summarize_delta(delta),
        )
        self._persist_turn_and_delta(thread_id, f"No ({question_id})" if question_id else "No", output)
        return output

    async def handle_message(
        self,
        thread_id: str,
        user_text: str,
        state_values: Optional[Dict[str, Any]] = None,
    ) -> ConversationTurnOutput:
        """Process a user steering message in a single LLM pass and stage ConversationDelta."""
        cleaned = user_text.strip()
        if cleaned.lower() == "yes":
            return await self.handle_yes_reply(thread_id)

        compact_context = build_compact_state_context(state_values or {})
        recent_turns = self._recent_turns(thread_id)

        if self.llm is not None and not self.mock_mode:
            output = await invoke_structured_json(
                self.llm,
                ConversationTurnOutput,
                [
                    SystemMessage(
                        content=(
                            "You are FixAI's conversation steering assistant. You never execute PowerShell "
                            "directly. In a single pass, reply concisely to the user and extract a structured "
                            "ConversationDelta reflecting any rejections, suggested hypotheses/solutions, "
                            "steering_notes, or approval decisions."
                        )
                    ),
                    HumanMessage(
                        content=(
                            f"Compact State Summary:\n{json.dumps(compact_context, indent=2)}\n\n"
                            f"Recent Turns:\n{json.dumps(recent_turns, indent=2)}\n\n"
                            f"New User Message: {cleaned}"
                        )
                    ),
                ],
            )
            if not output.proposed_changes_summary:
                output.proposed_changes_summary = summarize_delta(output.proposed_delta)
        else:
            output = _extract_mock_delta(cleaned)

        self._persist_turn_and_delta(thread_id, cleaned, output)
        return output

    def record_turn(self, thread_id: str, role: str, content: str) -> None:
        """Append a single conversational message to SQLite conversation_log."""
        if self.db_manager is None or not content:
            return
        turn_idx = self._next_turn_index(thread_id)
        self.db_manager.append_conversation_turn(thread_id, role, content, turn_idx)

    async def handle_intake_message(
        self,
        thread_id: str,
        user_text: str,
    ) -> PreDiagnosticChatOutput:
        """Converse with the user until a concrete PC/Windows issue is defined."""
        cleaned = user_text.strip()
        recent_turns = self._recent_turns(thread_id, limit=10)

        greeting_only = bool(
            re.fullmatch(
                r"(?i)(?:hi|hello|hey|yo|sup|good\s+(?:morning|afternoon|evening)|thanks|thank\s+you|ok|okay|help|test)[!?. ]*",
                cleaned,
            )
        )

        if greeting_only:
            out = PreDiagnosticChatOutput(
                reply_text="Hi! Tell me what Windows or PC issue you're experiencing, and once it's clear we can start troubleshooting.",
                problem_defined=False,
                refined_problem=None,
            )
        elif self.llm is not None and not self.mock_mode:
            out = await invoke_structured_json(
                self.llm,
                PreDiagnosticChatOutput,
                [
                    SystemMessage(
                        content=(
                            "You are FixAI, a helpful Windows troubleshooting assistant chatting with the user "
                            "before running any diagnostics or system commands. Have a natural, concise conversation "
                            "to understand their Windows/PC problem.\n"
                            "- If the user has not yet described a specific Windows/PC symptom, error, or issue to investigate, "
                            "set problem_defined=False, refined_problem=None, and ask a brief clarifying question.\n"
                            "- As soon as the problem is clearly defined (either in this message or together with recent turns), "
                            "set problem_defined=True, provide a clear 1-sentence summary in refined_problem, and in reply_text "
                            "briefly confirm the problem and let them know they can click 'Start Troubleshooting' below or add more details."
                        )
                    ),
                    HumanMessage(
                        content=(
                            f"Recent Turns:\n{json.dumps(recent_turns, indent=2)}\n\n"
                            f"New User Message: {cleaned}"
                        )
                    ),
                ],
            )
            if out.problem_defined and not (out.refined_problem and out.refined_problem.strip()):
                out.refined_problem = cleaned
        else:
            out = PreDiagnosticChatOutput(
                reply_text=f"Got it—I understand the issue is: {cleaned}. Click 'Start Troubleshooting' when you're ready, or share more details.",
                problem_defined=True,
                refined_problem=cleaned,
            )

        self.record_turn(thread_id, "user", cleaned)
        self.record_turn(thread_id, "agent", out.reply_text)
        return out
