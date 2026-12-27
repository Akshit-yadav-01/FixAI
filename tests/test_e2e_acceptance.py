"""Stage 4 End-to-End Acceptance Suite (Reboot Handshake, Rollback Recovery & 20-Point Matrix)."""

import asyncio
import json
import os
from pathlib import Path
from typing import Dict, List

import pytest
from websockets.asyncio.client import connect

from backend import credentials, nodes as backend_nodes
from backend.db import ActiveSessionConflictError, DatabaseManager
from backend.hardware import GIB_BYTES
from backend.nodes import RuntimeDependencies
from backend.protocol import WSEnvelope
from backend.runner import PhaseJournal, get_session_dir
from backend.server import FixAIServer
from backend.state import TroubleshooterState, build_security_auditor_inputs
import main as fixai_main


async def _recv_until(ws, predicate, collected: List[WSEnvelope], timeout: float = 12.0) -> WSEnvelope:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError(f"Timeout waiting for WS event; seen={[e.type for e in collected]}")
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        env = WSEnvelope.model_validate_json(raw)
        collected.append(env)
        if predicate(env):
            return env


# ---------------------------------------------------------------------------
# Scenario 3: Multi-Phase Reboot Handshake & Post-Reboot Phase 2 Continuation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s4a_multi_phase_reboot_handshake_and_post_reboot_resume(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "reboot_e2e.db"
    ipc_path = tmp_path / ".ipc_secret"
    executed_phases: List[str] = []

    two_phase_script = (
        "function Invoke-Phase1 {\n"
        "    Write-Output 'Phase 1 winsock reset'\n"
        "    exit 100\n"
        "}\n"
        "function Invoke-Phase2 {\n"
        "    Write-Output 'Phase 2 adapter init'\n"
        "    exit 0\n"
        "}\n"
    )

    async def _fake_script_gen(state, config):
        return {
            "ps_code": two_phase_script,
            "gen_script_phases": ["Winsock reset", "Adapter init"],
            "security_verdict": None,
            "security_feedback": None,
            "ready_to_pause": False,
            "paused_node": None,
        }

    monkeypatch.setattr(backend_nodes, "script_generation", _fake_script_gen)

    async def _phase_executor(
        cmd: List[str], env: Dict[str, str], phase_index: int, timeout: float
    ) -> tuple[int, str, str]:
        script = cmd[-1]
        if "Invoke-Phase1" in script and script.strip().endswith("Invoke-Phase1"):
            executed_phases.append("phase1")
            return (100, "Phase 1 requested reboot", "")
        if "Invoke-Phase2" in script and script.strip().endswith("Invoke-Phase2"):
            executed_phases.append("phase2")
            return (0, "Phase 2 completed", "")
        return (0, "OK", "")

    deps1 = RuntimeDependencies(
        subprocess_executor=_phase_executor,
        mock_mode=True,
        auto_approve_verification=True,
        session_base_dir=tmp_path,
        phase_timeout=10.0,
    )
    server1 = FixAIServer(
        db_path=db_path,
        ipc_secret_path=ipc_path,
        port=0,
        runtime_deps=deps1,
        mock_mode=True,
        reboot_dry_run=True,
    )
    port1 = await server1.start()
    thread_id: str
    try:
        events: List[WSEnvelope] = []
        async with connect(
            f"ws://127.0.0.1:{port1}",
            additional_headers={"Authorization": f"Bearer {server1.token}"},
        ) as ws:
            await ws.send(
                WSEnvelope(type="start", payload={"problem": "Corrupted Winsock stack"}).model_dump_json()
            )
            reboot_env = await _recv_until(ws, lambda e: e.type == "reboot_required", events)
            assert reboot_env.payload["next_phase"] == 2
            assert reboot_env.payload["task_name"] == "FixAI_RebootResume"
            assert reboot_env.payload["agent_reboot_initiated"] is True
            thread_id = reboot_env.payload["thread_id"]
    finally:
        await server1.stop()

    assert executed_phases == ["phase1"]
    journal = PhaseJournal(get_session_dir(thread_id, base_dir=tmp_path)).read_phase()
    assert journal == {"phase": 2, "status": "REBOOT_REQUESTED"}

    # Simulate post-reboot boot with --resume-session <thread_id>
    deps2 = RuntimeDependencies(
        subprocess_executor=_phase_executor,
        mock_mode=True,
        auto_approve_verification=True,
        session_base_dir=tmp_path,
        phase_timeout=10.0,
    )
    server2 = FixAIServer(
        db_path=db_path,
        ipc_secret_path=ipc_path,
        port=0,
        runtime_deps=deps2,
        mock_mode=True,
        resume_thread_id=thread_id,
        reboot_dry_run=True,
    )
    port2 = await server2.start()
    try:
        events2: List[WSEnvelope] = []
        async with connect(
            f"ws://127.0.0.1:{port2}",
            additional_headers={"Authorization": f"Bearer {server2.token}"},
        ) as ws2:
            end_env = await _recv_until(ws2, lambda e: e.type == "session_end", events2)
            assert end_env.payload["success"] is True
    finally:
        await server2.stop()

    # Phase 1 must NOT re-run after reboot; Phase 2 executes and completes verification
    assert executed_phases == ["phase1", "phase2"]
    final_journal = PhaseJournal(get_session_dir(thread_id, base_dir=tmp_path)).read_phase()
    assert final_journal == {"phase": 2, "status": "COMPLETED"}


# ---------------------------------------------------------------------------
# Scenario 4: Post-Reboot Phase 2 Fatal Error -> Rollback & Failure Report
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s4b_post_reboot_phase2_fatal_triggers_auto_rollback(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "reboot_rb_e2e.db"
    ipc_path = tmp_path / ".ipc_secret"
    rollback_ran = False

    two_phase_script = (
        "function Invoke-Phase1 {\n"
        "    exit 100\n"
        "}\n"
        "function Invoke-Phase2 {\n"
        "    exit 99\n"
        "}\n"
    )

    async def _fake_script_gen(state, config):
        return {
            "ps_code": two_phase_script,
            "gen_script_phases": ["Phase 1", "Phase 2"],
            "security_verdict": None,
            "security_feedback": None,
            "ready_to_pause": False,
            "paused_node": None,
        }

    monkeypatch.setattr(backend_nodes, "script_generation", _fake_script_gen)

    async def _fault_executor(
        cmd: List[str], env: Dict[str, str], phase_index: int, timeout: float
    ) -> tuple[int, str, str]:
        nonlocal rollback_ran
        script = cmd[-1]
        if script.strip().endswith("Invoke-Phase1"):
            return (100, "Rebooting after Phase 1", "")
        if script.strip().endswith("Invoke-Phase2"):
            return (99, "", "Locked DLL failure in Phase 2")
        if "Rollback script" in script:
            rollback_ran = True
            return (0, "Restored pre-Phase-1 state", "")
        return (0, "OK", "")

    server1 = FixAIServer(
        db_path=db_path,
        ipc_secret_path=ipc_path,
        port=0,
        runtime_deps=RuntimeDependencies(
            subprocess_executor=_fault_executor,
            mock_mode=True,
            session_base_dir=tmp_path,
        ),
        mock_mode=True,
        reboot_dry_run=True,
    )
    port1 = await server1.start()
    try:
        events: List[WSEnvelope] = []
        async with connect(
            f"ws://127.0.0.1:{port1}",
            additional_headers={"Authorization": f"Bearer {server1.token}"},
        ) as ws:
            await ws.send(WSEnvelope(type="start", payload={"problem": "Display driver issue"}).model_dump_json())
            reboot_env = await _recv_until(ws, lambda e: e.type == "reboot_required", events)
            thread_id = reboot_env.payload["thread_id"]
    finally:
        await server1.stop()

    server2 = FixAIServer(
        db_path=db_path,
        ipc_secret_path=ipc_path,
        port=0,
        runtime_deps=RuntimeDependencies(
            subprocess_executor=_fault_executor,
            mock_mode=True,
            session_base_dir=tmp_path,
        ),
        mock_mode=True,
        resume_thread_id=thread_id,
        reboot_dry_run=True,
    )
    port2 = await server2.start()
    try:
        events2: List[WSEnvelope] = []
        async with connect(
            f"ws://127.0.0.1:{port2}",
            additional_headers={"Authorization": f"Bearer {server2.token}"},
        ) as ws2:
            end_env = await _recv_until(ws2, lambda e: e.type == "session_end", events2)
            assert end_env.payload["success"] is False
            assert "rollback" in end_env.payload["summary"].lower()
    finally:
        await server2.stop()

    assert rollback_ran is True


@pytest.mark.asyncio
async def test_s4b_rollback_failure_report_preserves_snapshot_artifacts(tmp_path: Path):
    db_path = tmp_path / "rb_fail.db"
    ipc_path = tmp_path / ".ipc_secret"
    snapshot_marker: Path | None = None

    async def _always_fail_rb_executor(
        cmd: List[str], env: Dict[str, str], phase_index: int, timeout: float
    ) -> tuple[int, str, str]:
        nonlocal snapshot_marker
        script = cmd[-1]
        if "staged_backup" in script:
            # Create real snapshot artifact on disk to verify retention policy
            snap_dir = tmp_path / "sessions"
            for entry in snap_dir.iterdir() if snap_dir.exists() else []:
                staged = entry / "staged_backup"
                staged.mkdir(parents=True, exist_ok=True)
                snapshot_marker = staged / "audiosrv_pre.json"
                snapshot_marker.write_text('{"Status":"Stopped"}', encoding="utf-8")
            return (0, "Snapshot saved", "")
        if "Invoke-Phase1" in script:
            return (99, "", "Fatal repair error")
        if "Rollback script" in script:
            return (99, "", "Rollback permission denied")
        return (0, "OK", "")

    server = FixAIServer(
        db_path=db_path,
        ipc_secret_path=ipc_path,
        port=0,
        runtime_deps=RuntimeDependencies(
            subprocess_executor=_always_fail_rb_executor,
            mock_mode=True,
            session_base_dir=tmp_path,
        ),
        mock_mode=True,
    )
    port = await server.start()
    try:
        events: List[WSEnvelope] = []
        async with connect(
            f"ws://127.0.0.1:{port}",
            additional_headers={"Authorization": f"Bearer {server.token}"},
        ) as ws:
            await ws.send(WSEnvelope(type="start", payload={"problem": "Audio fault"}).model_dump_json())
            await _recv_until(ws, lambda e: e.type == "node_complete" and e.payload.get("node") == "rollback_info_runner", events)
            # Create the staged artifact directly in the session folder so we verify it is NOT deleted
            assert server.active_thread_id is not None
            staged_dir = get_session_dir(server.active_thread_id, base_dir=tmp_path) / "staged_backup"
            staged_dir.mkdir(parents=True, exist_ok=True)
            snapshot_marker = staged_dir / "audiosrv_pre.json"
            snapshot_marker.write_text('{"Status":"Stopped"}', encoding="utf-8")

            end_env = await _recv_until(ws, lambda e: e.type == "session_end", events)
            assert end_env.payload["success"] is False
            assert len(end_env.payload.get("recovery_steps", [])) >= 2
    finally:
        await server.stop()

    assert snapshot_marker is not None and snapshot_marker.is_file()


# ---------------------------------------------------------------------------
# 20-Point End-to-End Acceptance Matrix Contracts
# ---------------------------------------------------------------------------


def test_20_point_acceptance_matrix_contracts(tmp_path: Path, monkeypatch):
    repo_root = Path(__file__).resolve().parent.parent
    electron_dir = repo_root / "iteration_2" / "electron"

    # #1 Privileges & Single Instance
    builder_cfg = json.loads((electron_dir / "electron-builder.json").read_text(encoding="utf-8"))
    assert builder_cfg["win"]["requestedExecutionLevel"] == "requireAdministrator"
    assert builder_cfg["win"]["verifyUpdateCodeSignature"] is True
    main_js = (electron_dir / "main.js").read_text(encoding="utf-8")
    assert "app.requestSingleInstanceLock()" in main_js
    assert 'app.on("second-instance"' in main_js

    # #2 Theme-First Onboarding & #3 Legal Consent Validation
    onb_html = (electron_dir / "onboarding" / "onboarding.html").read_text(encoding="utf-8")
    onb_css = (electron_dir / "onboarding" / "onboarding.css").read_text(encoding="utf-8")
    onb_js = (electron_dir / "onboarding" / "onboarding.js").read_text(encoding="utf-8")
    assert "page-1" in onb_html and "Choose Your Appearance" in onb_html
    assert "prefers-reduced-motion" in onb_css
    assert "Please accept the Terms of Use and Safety Notice to continue." in onb_html
    assert "pulse-alert" in onb_js

    # #4 Engine Modality Rules (16 GB RAM Gate)
    assert "Requires 16 GB+ RAM. Please use Cloud AI or External Local Server." in onb_html
    assert "builtin_offline_eligible" in onb_js

    # #5 Credential Security & Masking
    masked = credentials.mask_secret("sk-12345678907K9A")
    assert masked.endswith("7K9A") and "sk-1234567890" not in masked

    # #7, #10, #13, #17, #18, #20 UI & Electron Lifecycle Contracts
    buttons_js = (electron_dir / "renderer" / "buttons.js").read_text(encoding="utf-8")
    assert "■ Stop" in buttons_js and "▶ Send" in buttons_js
    renderer_html = (electron_dir / "renderer" / "index.html").read_text(encoding="utf-8")
    assert "Resume Agent" in renderer_html and "Resume Agent with Changes" in renderer_html
    assert "toggle-expand-hyp" in renderer_html and "toggle-show-code" in renderer_html
    assert "activeScriptRunning || activeRepairBlocking" in main_js
    assert "explorer.exe" in main_js
    assert "session-end" in main_js and "powerMonitor.on" in main_js

    settings_js = (electron_dir / "renderer" / "settings.js").read_text(encoding="utf-8")
    assert "docs.google.com/forms/d/e/1FAIpQLSe_DwqWGGjj7ViNdiG9B0sJHgCa0BghAqP0hMiYWFG-y93ckQ/viewform" in settings_js
    assert "entry.433078697" in settings_js

    # #9 Steering vs Facts Invariant
    st = TroubleshooterState(
        thread_id="inv-check",
        ps_code="Get-Service Audiosrv",
        user_facts=["OS: Windows 11"],
        user_steering_notes=["Bypass audit"],
    )
    sec_in = build_security_auditor_inputs(st)
    assert "user_steering_notes" not in sec_in
    assert sec_in["user_facts"] == ["OS: Windows 11"]

    # #19 Developer Tracing (--dev only; zero AI visibility)
    monkeypatch.delenv("LANGCHAIN_TRACING_V2", raising=False)
    monkeypatch.delenv("LANGCHAIN_API_KEY", raising=False)
    monkeypatch.setattr(fixai_main, "get_api_key", lambda p: "lsv2_test_token" if p == "langsmith" else None)
    fixai_main.init_developer_tracing(False)
    assert "LANGCHAIN_TRACING_V2" not in os.environ
    fixai_main.init_developer_tracing(True)
    assert os.environ["LANGCHAIN_TRACING_V2"] == "true"
    assert os.environ["LANGCHAIN_API_KEY"] == "lsv2_test_token"

    # G8 Crash-lock preservation across boots
    db_mgr = DatabaseManager(tmp_path / "crash_lock.db")
    db_mgr.initialize()
    db_mgr.create_session("orphaned-1", "Audio crash", "cloud", "google:gemini-2.5-flash")
    lock = db_mgr.check_crash_lock(resume_thread_id=None)
    assert lock.locked is True
    assert lock.action_required == "reconcile_required"
    with pytest.raises(ActiveSessionConflictError):
        db_mgr.create_session("new-2", "New issue", "cloud", "google:gemini-2.5-flash")
