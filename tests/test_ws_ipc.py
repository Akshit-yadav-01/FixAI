"""Stage 2 tests: WebSocket IPC auth, safe-stop/delta patching, ConversationHandler, and S2A offline engine."""

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from backend.conversation_handler import ConversationHandler
from backend.db import DatabaseManager
from backend.llama_manager import LlamaManager
from backend.nodes import RuntimeDependencies
from backend.offline_manifest_verifier import (
    ZipSlipError,
    calculate_upgrade_storage,
    safe_extract_zip,
    verify_offline_manifest,
)
from backend.protocol import WSEnvelope
from backend.server import FixAIServer


# ---------------------------------------------------------------------------
# S2A: Ed25519 Manifest Verifier, Zip-Slip, Storage Math & LlamaManager
# ---------------------------------------------------------------------------


def test_ed25519_manifest_verification_and_tamper_rejection():
    private_key = ed25519.Ed25519PrivateKey.generate()
    pub_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")

    manifest = b'{"version": 2, "tiers": {"vram_4gb": {"size_bytes": 1000}}}'
    sig = private_key.sign(manifest)

    assert verify_offline_manifest(manifest, sig, public_key_b64=pub_b64) is True
    assert verify_offline_manifest(manifest + b" ", sig, public_key_b64=pub_b64) is False
    assert verify_offline_manifest(manifest, b"bad-sig", public_key_b64=pub_b64) is False


def test_safe_extract_zip_blocks_zip_slip(tmp_path: Path):
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../escaped.txt", "pwned")

    with pytest.raises(ZipSlipError):
        safe_extract_zip(evil_zip, tmp_path / "dest")

    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("runtime/llama-server.exe", "binary")

    extracted = safe_extract_zip(good_zip, tmp_path / "dest_ok")
    assert len(extracted) == 1
    assert extracted[0].read_text() == "binary"


def test_storage_upgrade_math():
    plan = calculate_upgrade_storage(
        new_model_size_bytes=8 * 1024**3,
        current_model_size_bytes=2 * 1024**3,
        download_buffer_bytes=512 * 1024**2,
        free_disk_bytes=20 * 1024**3,
    )
    assert plan.net_storage_difference_bytes == 6 * 1024**3
    assert plan.peak_staging_storage_required_bytes == (8 * 1024**3 + 512 * 1024**2)
    assert plan.net_difference_label == "+6.0 GB required"
    assert plan.has_sufficient_space is True


@pytest.mark.asyncio
async def test_llama_manager_fallback_ladder_and_safe_replacement(tmp_path: Path):
    exe_path = tmp_path / "runtime" / "llama-server.exe"
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    exe_path.write_bytes(b"fake-llama-server")
    exe_hash = hashlib.sha256(b"fake-llama-server").hexdigest()

    model_main = tmp_path / "models" / "main.gguf"
    model_main.parent.mkdir(parents=True, exist_ok=True)
    model_main.write_bytes(b"main-model-v1")
    model_hash = hashlib.sha256(b"main-model-v1").hexdigest()

    spawned_cmds: List[List[str]] = []

    class _FakeProc:
        def poll(self):
            return None

        def terminate(self):
            pass

    def _launcher(cmd: List[str]):
        spawned_cmds.append(cmd)
        return _FakeProc()

    # Fail first two GPU attempts, succeed on CPU fallback
    health_calls = 0

    async def _health_check(base_url: str, api_key: str) -> bool:
        nonlocal health_calls
        health_calls += 1
        assert base_url.startswith("http://127.0.0.1:")
        return health_calls >= 3

    mgr = LlamaManager(
        runtime_dir=tmp_path / "runtime",
        models_dir=tmp_path / "models",
        staging_dir=tmp_path / "staging",
        process_launcher=_launcher,
        health_checker=_health_check,
    )

    res = await mgr.start_with_fallback(
        model_main,
        preferred_backend="cuda12",
        exe_path=exe_path,
        expected_exe_sha256=exe_hash,
        expected_model_sha256=model_hash,
    )
    assert res.ok is True
    assert res.active_backend == "cpu"
    assert len(res.attempts) == 3
    assert [a.tier_name for a in res.attempts] == [
        "preferred_gpu",
        "reduced_gpu_offload",
        "cpu_fallback",
    ]
    assert "--host" in spawned_cmds[-1] and "127.0.0.1" in spawned_cmds[-1]

    # Safe model replacement: staged model must pass SHA-256 + smoke test before deleting old model
    staged = tmp_path / "staging" / "model_v2.gguf"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged_bytes = b"main-model-v2-upgraded"
    staged.write_bytes(staged_bytes)
    staged_hash = hashlib.sha256(staged_bytes).hexdigest()

    smoke_ran = False

    async def _smoke(path: Path) -> bool:
        nonlocal smoke_ran
        smoke_ran = True
        assert path == staged
        return True

    replace_res = await mgr.safe_replace_model(
        staged,
        model_main,
        expected_sha256=staged_hash,
        expected_size_bytes=len(staged_bytes),
        smoke_test_fn=_smoke,
        preferred_backend="cpu",
        exe_path=exe_path,
    )
    assert smoke_ran is True
    assert replace_res.ok is True
    assert model_main.read_bytes() == staged_bytes
    assert not staged.exists()
    assert not model_main.with_suffix(".gguf.old").exists()

    # Full ladder failure surfaces UI action buttons
    always_fail_mgr = LlamaManager(
        runtime_dir=tmp_path / "runtime",
        models_dir=tmp_path / "models",
        process_launcher=_launcher,
        health_checker=lambda _u, _k: False,
    )
    fail_res = await always_fail_mgr.start_with_fallback(model_main, preferred_backend="cpu")
    assert fail_res.ok is False
    assert fail_res.ui_actions == ["Retry with CPU", "Open AI Settings"]


# ---------------------------------------------------------------------------
# S2B: Single-Pass ConversationHandler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_conversation_handler_single_pass_and_yes_bypass(tmp_path: Path):
    db_mgr = DatabaseManager(tmp_path / "conv.db")
    db_mgr.initialize()

    llm_calls = 0

    class _FakeStructuredLLM:
        def with_structured_output(self, schema):
            class _Runnable:
                async def ainvoke(self, messages):
                    nonlocal llm_calls
                    llm_calls += 1
                    from backend.conversation_handler import ConversationTurnOutput
                    from backend.state import ConversationDelta

                    return ConversationTurnOutput(
                        reply_text="Queued Realtek driver reinstall.",
                        proposed_delta=ConversationDelta(
                            reject_current_solution=True,
                            reject_reason="Skip registry edit",
                            suggested_solutions=["Reinstall Realtek driver"],
                            steering_notes="Do not touch registry",
                        ),
                    )

            return _Runnable()

    handler = ConversationHandler(llm=_FakeStructuredLLM(), db_manager=db_mgr)
    turn = await handler.handle_message(
        "t-conv",
        "Don't touch the registry. Try reinstalling the Realtek driver instead",
        {"exact_problem": "No audio", "user_facts": ["OS: Windows 11"]},
    )
    assert llm_calls == 1
    assert turn.proposed_delta.reject_current_solution is True
    assert turn.proposed_delta.suggested_solutions == ["Reinstall Realtek driver"]
    assert db_mgr.get_conversation_delta("t-conv") is not None

    # "Yes" quick reply must bypass the LLM entirely
    yes_turn = await handler.handle_yes_reply("t-conv", "q-1")
    assert llm_calls == 1
    assert yes_turn.proposed_delta.decision == "approved"


# ---------------------------------------------------------------------------
# S2C & S2D: WebSocket IPC Server Auth, Pause/Resume & Delta Patching
# ---------------------------------------------------------------------------


async def _recv_until(ws, predicate, collected: List[WSEnvelope], timeout: float = 10.0) -> WSEnvelope:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for WS event; collected={[e.type for e in collected]}")
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        env = WSEnvelope.model_validate_json(raw)
        collected.append(env)
        if predicate(env):
            return env


@pytest.mark.asyncio
async def test_ws_ipc_auth_pause_steering_resume_and_monotonic_seq(tmp_path: Path):
    db_path = tmp_path / "ws_fixai.db"
    ipc_secret_path = tmp_path / ".ipc_secret"
    script_finished_cleanly = False

    async def _slow_evidence_executor(
        cmd: List[str], env: Dict[str, str], phase_index: int, timeout: float
    ) -> tuple[int, str, str]:
        nonlocal script_finished_cleanly
        script = cmd[-1]
        if "Get-Service" in script:
            await asyncio.sleep(0.2)
            script_finished_cleanly = True
            return (0, "Name: Audiosrv | Status: Stopped | StartType: Disabled", "")
        return (0, "OK", "")

    deps = RuntimeDependencies(
        subprocess_executor=_slow_evidence_executor,
        mock_mode=True,
        auto_approve_verification=True,
        session_base_dir=tmp_path,
        phase_timeout=10.0,
    )
    server = FixAIServer(
        db_path=db_path,
        ipc_secret_path=ipc_secret_path,
        port=0,
        runtime_deps=deps,
        mock_mode=True,
    )
    port = await server.start()
    try:
        # 1. Verify .ipc_secret handshake file schema
        secret_data = json.loads(ipc_secret_path.read_text(encoding="utf-8"))
        assert secret_data["port"] == port
        assert secret_data["token"] == server.token
        assert isinstance(secret_data["pid"], int)
        assert isinstance(secret_data["nonce"], str)

        uri = f"ws://127.0.0.1:{port}"

        # 2. Unauthenticated or bad Bearer token must be rejected
        with pytest.raises(InvalidStatus) as exc_info:
            async with connect(uri):
                pass
        assert exc_info.value.response.status_code == 401

        with pytest.raises(InvalidStatus):
            async with connect(uri, additional_headers={"Authorization": "Bearer wrong-token"}):
                pass

        # 3. Connect authenticated client
        events: List[WSEnvelope] = []
        async with connect(
            uri,
            additional_headers={"Authorization": f"Bearer {server.token}"},
        ) as ws:
            # Correlated RPC check
            await ws.send(
                WSEnvelope(type="close_check", request_id="req-close-1", payload={}).model_dump_json()
            )
            close_env = await _recv_until(
                ws, lambda e: e.request_id == "req-close-1", events
            )
            assert close_env.type == "close_status"
            assert close_env.payload["can_close"] is True

            # Start troubleshooting session
            await ws.send(
                WSEnvelope(
                    type="start",
                    request_id="req-start-1",
                    payload={"problem": "No audio from speakers"},
                ).model_dump_json()
            )

            # Wait until intake completes, then send stop while evidence script runs
            await _recv_until(
                ws,
                lambda e: e.type == "node_complete" and e.payload.get("node") == "initiator",
                events,
            )
            await ws.send(WSEnvelope(type="stop", request_id="req-stop-1", payload={}).model_dump_json())

            paused_env = await _recv_until(ws, lambda e: e.type == "paused", events)
            assert paused_env.payload["reason"] == "user_stop_requested"
            assert script_finished_cleanly is True

            # Send steering message while paused
            await ws.send(
                WSEnvelope(
                    type="user_message",
                    request_id="req-msg-1",
                    payload={"text": "Don't touch the registry. Try reinstalling Realtek driver"},
                ).model_dump_json()
            )
            chat_env = await _recv_until(ws, lambda e: e.type == "chat_reply", events)
            assert chat_env.payload["proposed_delta"]["reject_current_solution"] is True
            assert "Reinstalling Realtek driver" in chat_env.payload["proposed_delta"]["suggested_solutions"] or \
                   "reinstalling Realtek driver" in chat_env.payload["proposed_delta"]["suggested_solutions"]

            assert server.active_thread_id is not None
            assert server.db_manager.get_conversation_delta(server.active_thread_id) is not None

            # Resume with changes -> patches TroubleshooterState and completes workflow
            await ws.send(
                WSEnvelope(
                    type="resume_with_changes",
                    request_id="req-resume-1",
                    payload={},
                ).model_dump_json()
            )
            await _recv_until(ws, lambda e: e.type == "resumed", events)
            end_env = await _recv_until(ws, lambda e: e.type == "session_end", events)
            assert end_env.payload["success"] is True

            # Verify ConversationDelta was merged into state and cleared from SQLite
            snapshot = await server.compiled_graph.aget_state(
                {"configurable": {"thread_id": server.active_thread_id}}
            )
            assert "Don't touch the registry. Try reinstalling Realtek driver" in snapshot.values["user_steering_notes"]
            assert server.db_manager.get_conversation_delta(server.active_thread_id) is None

            # Verify monotonically increasing frame sequence IDs
            seqs = [e.seq for e in events]
            assert seqs == sorted(seqs)
            assert len(set(seqs)) == len(seqs)
            assert seqs[0] >= 1
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_ws_ipc_resume_without_changes_discards_delta(tmp_path: Path):
    server = FixAIServer(
        db_path=tmp_path / "ws_discard.db",
        ipc_secret_path=tmp_path / ".ipc_secret",
        port=0,
        runtime_deps=RuntimeDependencies(
            mock_mode=True,
            auto_approve_verification=True,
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
            await ws.send(
                WSEnvelope(type="start", payload={"problem": "Audio muted"}).model_dump_json()
            )
            await _recv_until(
                ws,
                lambda e: e.type == "node_complete" and e.payload.get("node") == "intake",
                events,
            )
            await ws.send(WSEnvelope(type="stop", payload={}).model_dump_json())
            await _recv_until(ws, lambda e: e.type == "paused", events)

            await ws.send(
                WSEnvelope(
                    type="user_message",
                    payload={"text": "Temporary note that should be discarded"},
                ).model_dump_json()
            )
            await _recv_until(ws, lambda e: e.type == "chat_reply", events)

            await ws.send(WSEnvelope(type="resume_without_changes", payload={}).model_dump_json())
            await _recv_until(ws, lambda e: e.type == "resumed", events)
            await _recv_until(ws, lambda e: e.type == "session_end", events)

            assert server.active_thread_id is not None
            snapshot = await server.compiled_graph.aget_state(
                {"configurable": {"thread_id": server.active_thread_id}}
            )
            assert snapshot.values["user_steering_notes"] == []
            assert server.db_manager.get_conversation_delta(server.active_thread_id) is None
    finally:
        await server.stop()
