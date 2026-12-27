"""Stage 1 standalone CLI integration tests for GraphRunner, Watchdog, Rollback, and Graph."""

import asyncio
import sys
from pathlib import Path
from typing import Dict, List

import pytest

from backend.db import DatabaseManager
from backend.graph import build_troubleshooter_graph, open_checkpointer
from backend.nodes import RuntimeDependencies
from backend.runner import (
    GraphRunner,
    PhaseJournal,
    WindowsJobObject,
    build_sanitized_env,
    initiate_reboot_handshake,
    redact_secrets,
    run_phase_with_watchdog,
)
from backend.state import ConversationDelta, TroubleshooterState


def test_sanitized_env_and_secret_redaction(monkeypatch):
    monkeypatch.setenv("LANGCHAIN_API_KEY", "lsv2_pt_secret1234567890")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-secret-key-999999")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-key-1234567890")
    monkeypatch.setenv("FIXAI_SAFE_VAR", "keep_me")

    sanitized = build_sanitized_env()
    assert "LANGCHAIN_API_KEY" not in sanitized
    assert "LANGCHAIN_TRACING_V2" not in sanitized
    assert "TAVILY_API_KEY" not in sanitized
    assert "OPENAI_API_KEY" not in sanitized
    assert sanitized["FIXAI_SAFE_VAR"] == "keep_me"

    raw = "Authorization: Bearer my-secret-token-1234 key=sk-abcdef1234567890 tvly-xyz1234567890"
    scrubbed = redact_secrets(raw)
    assert "my-secret-token-1234" not in scrubbed
    assert "sk-abcdef1234567890" not in scrubbed
    assert "tvly-xyz1234567890" not in scrubbed
    assert "[REDACTED]" in scrubbed


@pytest.mark.asyncio
async def test_watchdog_timeout_kills_subprocess_and_job_object(tmp_path: Path):
    cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
    session_dir = tmp_path / "session_timeout"

    result = await run_phase_with_watchdog(
        cmd,
        phase_index=1,
        total_phases=1,
        timeout=0.4,
        session_dir=session_dir,
    )

    assert result.timed_out is True
    assert result.fatal is True
    assert result.exit_code == 99
    assert result.classification == "fatal"
    assert PhaseJournal(session_dir).read_phase()["status"] == "FAILED"

    if sys.platform == "win32":
        with WindowsJobObject() as job:
            assert job.handle is not None


@pytest.mark.asyncio
async def test_standalone_graph_happy_path_and_sequential_verification(tmp_path: Path):
    db_path = tmp_path / "fixai.db"
    deps = RuntimeDependencies(
        mock_mode=True,
        auto_approve_verification=True,
        session_base_dir=tmp_path,
        phase_timeout=10.0,
    )

    async with open_checkpointer(db_path) as checkpointer:
        compiled = build_troubleshooter_graph(checkpointer=checkpointer)
        runner = GraphRunner(compiled)
        initial = TroubleshooterState(
            thread_id="standalone-happy",
            user_message="No sound from speakers",
            web_search_enabled=False,
        ).model_dump()

        outcome = await runner.run(initial, thread_id="standalone-happy", runtime_deps=deps)

    assert outcome.status == "completed"
    final = outcome.final_state
    assert final["problem_resolved"] is True
    assert final["approved_by_user"] is True
    assert len(final["user_facts"]) >= 3
    assert final["rollback_security_passed"] is True

    # Pre-generated rollback invariant & sequential verification order
    rb_sec_idx = outcome.visited_nodes.index("rollback_security_auditor")
    script_run_idx = outcome.visited_nodes.index("script_runner")
    verif_run_idx = outcome.visited_nodes.index("verification_runner")
    verif_out_idx = outcome.visited_nodes.index("verification_output")
    verif_human_idx = outcome.visited_nodes.index("verification_human_approval")

    assert rb_sec_idx < script_run_idx
    assert script_run_idx < verif_run_idx < verif_out_idx < verif_human_idx


@pytest.mark.asyncio
async def test_exit_99_triggers_auto_rollback_with_rollback_code(tmp_path: Path):
    db_path = tmp_path / "fixai_rb.db"
    executed_scripts: List[str] = []

    async def _recording_executor(
        cmd: List[str], env: Dict[str, str], phase_index: int, timeout: float
    ) -> tuple[int, str, str]:
        script = cmd[-1]
        executed_scripts.append(script)
        assert "LANGCHAIN_API_KEY" not in env
        if "Invoke-Phase1" in script:
            return (99, "", "Simulated fatal mutation failure")
        if "Rollback script" in script:
            return (0, "Rollback succeeded", "")
        return (0, "OK", "")

    deps = RuntimeDependencies(
        subprocess_executor=_recording_executor,
        mock_mode=True,
        session_base_dir=tmp_path,
        phase_timeout=10.0,
    )

    async with open_checkpointer(db_path) as checkpointer:
        compiled = build_troubleshooter_graph(checkpointer=checkpointer)
        runner = GraphRunner(compiled)
        initial = TroubleshooterState(
            thread_id="standalone-rb-99",
            user_message="No sound from speakers",
            web_search_enabled=False,
        ).model_dump()

        outcome = await runner.run(initial, thread_id="standalone-rb-99", runtime_deps=deps)

    assert outcome.status == "completed"
    assert "auto_rollback" in outcome.visited_nodes
    assert "verification_runner" not in outcome.visited_nodes
    assert outcome.final_state["rollback_output"]["succeeded"] is True
    assert any("Rollback script" in s for s in executed_scripts)


@pytest.mark.asyncio
async def test_watchdog_timeout_in_graph_triggers_auto_rollback(tmp_path: Path):
    db_path = tmp_path / "fixai_timeout_rb.db"

    async def _slow_remediation_executor(
        cmd: List[str], env: Dict[str, str], phase_index: int, timeout: float
    ) -> tuple[int, str, str]:
        script = cmd[-1]
        if "Invoke-Phase1" in script:
            await asyncio.sleep(1.0)
            return (0, "unreachable", "")
        return (0, "OK", "")

    deps = RuntimeDependencies(
        subprocess_executor=_slow_remediation_executor,
        mock_mode=True,
        session_base_dir=tmp_path,
        phase_timeout=0.15,
    )

    async with open_checkpointer(db_path) as checkpointer:
        compiled = build_troubleshooter_graph(checkpointer=checkpointer)
        runner = GraphRunner(compiled)
        initial = TroubleshooterState(
            thread_id="standalone-timeout-rb",
            user_message="No sound from speakers",
            web_search_enabled=False,
        ).model_dump()

        outcome = await runner.run(initial, thread_id="standalone-timeout-rb", runtime_deps=deps)

    assert "auto_rollback" in outcome.visited_nodes
    assert outcome.final_state["execution_output"]["timed_out"] is True
    assert outcome.final_state["rollback_output"]["succeeded"] is True


@pytest.mark.asyncio
async def test_evidence_concurrency_cap_and_tavily_bypass(tmp_path: Path):
    db_path = tmp_path / "fixai_cap.db"
    active_workers = 0
    max_observed_workers = 0
    tavily_calls = 0

    async def _slow_evidence_exec(
        cmd: List[str], env: Dict[str, str], phase_index: int, timeout: float
    ) -> tuple[int, str, str]:
        nonlocal active_workers, max_observed_workers
        script = cmd[-1]
        if "Get-Service" in script or "Get-PnpDevice" in script:
            active_workers += 1
            max_observed_workers = max(max_observed_workers, active_workers)
            await asyncio.sleep(0.05)
            active_workers -= 1
        return (0, "OK", "")

    def _mock_tavily(_query: str, _key: str) -> str:
        nonlocal tavily_calls
        tavily_calls += 1
        return "should-not-run"

    deps = RuntimeDependencies(
        subprocess_executor=_slow_evidence_exec,
        tavily_search_fn=_mock_tavily,
        mock_mode=True,
        auto_approve_verification=True,
        session_base_dir=tmp_path,
    )

    # Bypass initiator's 2-task limit by entering directly after initiator or monkeypatching initiator tasks
    from backend import nodes as backend_nodes

    orig_initiator = backend_nodes.initiator

    async def _five_task_initiator(state, config):
        res = await orig_initiator(state, config)
        res["evidence_required"] = [f"Check service task {i}" for i in range(5)]
        res["search_queries"] = ["should be bypassed"]
        return res

    backend_nodes.initiator = _five_task_initiator
    try:
        async with open_checkpointer(db_path) as checkpointer:
            compiled = build_troubleshooter_graph(checkpointer=checkpointer)
            runner = GraphRunner(compiled)
            initial = TroubleshooterState(
                thread_id="standalone-cap",
                user_message="No sound from speakers",
                web_search_enabled=False,
            ).model_dump()

            outcome = await runner.run(initial, thread_id="standalone-cap", runtime_deps=deps)
    finally:
        backend_nodes.initiator = orig_initiator

    assert outcome.status == "completed"
    assert len(outcome.final_state["collected_evidence"]) == 5
    assert 1 <= max_observed_workers <= 3
    assert tavily_calls == 0


@pytest.mark.asyncio
async def test_safe_stop_and_delta_resume_from_sqlite_checkpoint(tmp_path: Path):
    db_path = tmp_path / "fixai_pause.db"
    db_mgr = DatabaseManager(db_path)
    db_mgr.initialize()
    db_mgr.create_session("pause-thread", "Audio pause", "mock", "mock-model")

    deps = RuntimeDependencies(
        mock_mode=True,
        auto_approve_verification=True,
        session_base_dir=tmp_path,
    )

    async with open_checkpointer(db_path) as checkpointer:
        compiled = build_troubleshooter_graph(checkpointer=checkpointer)
        runner = GraphRunner(compiled, db_manager=db_mgr)
        runner.request_stop()

        initial = TroubleshooterState(
            thread_id="pause-thread",
            user_message="No sound from speakers",
            web_search_enabled=False,
        ).model_dump()

        paused_outcome = await runner.run(initial, thread_id="pause-thread", runtime_deps=deps)
        assert paused_outcome.status == "paused"
        assert paused_outcome.paused_node == "intake"
        assert db_mgr.get_session("pause-thread")["status"] == "paused"

        delta = ConversationDelta(
            steering_notes="Also check headphone jack",
            suggested_solutions=["Verify Audiosrv and restart audio endpoint"],
        )
        await runner.apply_conversation_delta("pause-thread", delta)
        runner.clear_stop()

        resumed_outcome = await runner.run(None, thread_id="pause-thread", runtime_deps=deps)

    assert resumed_outcome.status == "completed"
    assert "Also check headphone jack" in resumed_outcome.final_state["user_steering_notes"]
    assert resumed_outcome.final_state["problem_resolved"] is True


def test_reboot_handshake_dry_run_flushes_wal_and_stages_task(tmp_path: Path):
    db_path = tmp_path / "fixai_reboot.db"
    db_mgr = DatabaseManager(db_path)
    db_mgr.initialize()

    info = initiate_reboot_handshake(
        "reboot-thread-1",
        next_phase=2,
        db_manager=db_mgr,
        session_base_dir=tmp_path,
        app_executable=r"C:\Program Files\FixAI\FixAI.exe",
        dry_run=True,
    )

    assert info["status"] == "REBOOT_REQUESTED"
    assert info["next_phase"] == 2
    assert "FixAI_RebootResume" in info["register_script"]
    assert "-RunLevel Highest" in info["register_script"]
    assert "--resume-session reboot-thread-1" in info["register_script"]

    journal = PhaseJournal(tmp_path / "sessions" / "reboot-thread-1").read_phase()
    assert journal == {"phase": 2, "status": "REBOOT_REQUESTED"}
