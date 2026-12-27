"""Comprehensive regression tests verifying alignment with docs/designs/fixai_architecture_combined.markdown."""

import asyncio
import hashlib
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional
import zipfile

import httpx
from langchain_core.messages import AIMessage, HumanMessage
import pytest
from websockets.asyncio.client import connect

from backend import graph as backend_graph
from backend import nodes as backend_nodes
from backend.conversation_handler import ConversationHandler
from backend.db import DatabaseManager
from backend.llama_manager import LlamaLaunchResult, LlamaManager
from backend.llm_factory import get_chat_model, invoke_structured_json, is_builtin_offline_llm
from backend.models_dev_manager import ModelsDevManager
from backend.offline_manifest_verifier import (
    NETWORK_RETRY_GUIDANCE,
    OfflineManifestManager,
    download_offline_assets,
)
from backend.protocol import WSEnvelope
from backend.runner import (
    GraphRunner,
    PhaseResult,
    log_agent_event,
    run_phase_with_lock_retry,
    run_tier2_health_gate_and_rollback,
    setup_agent_logger,
)
from backend.server import FixAIServer
from backend.state import ConversationDelta, HypothesisPhase, TroubleshooterState
import main as fixai_main


# ---------------------------------------------------------------------------
# 1 & 2. Bundled Signed Manifest, Downloader & Builtin Offline JSON Schema
# ---------------------------------------------------------------------------


def test_bundled_offline_manifest_has_real_hashes_and_valid_sig():
    mgr = OfflineManifestManager()
    manifest, verified = mgr.load_verified_fallback()
    assert verified is True
    assert manifest["version"] == 2
    raw = json.dumps(manifest)
    assert "<placeholder" not in raw
    for tier in manifest["tiers"].values():
        assert len(tier["sha256"]) == 64


@pytest.mark.asyncio
async def test_download_offline_assets_streams_verifies_and_extracts(tmp_path: Path):
    gguf_bytes = b"GGUF-mock-weights-content"
    gguf_sha = hashlib.sha256(gguf_bytes).hexdigest()

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("bin/llama-server.exe", b"mock-llama-exe")
        zf.writestr("bin/ggml.dll", b"mock-dll")
    zip_bytes = zip_buf.getvalue()
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()

    manifest = {
        "version": 2,
        "llama.cpp": {
            "version": "b11946",
            "assets": {
                "cpu": {
                    "url": "https://example.invalid/llama-cpu.zip",
                    "sha256": zip_sha,
                    "size": len(zip_bytes),
                }
            },
        },
        "tiers": {
            "vram_4gb": {
                "model": "Qwen3.5-4B-GGUF-GSQ",
                "size_bytes": len(gguf_bytes),
                "sha256": gguf_sha,
                "urls": ["https://example.invalid/model.gguf"],
            }
        },
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".zip"):
            return httpx.Response(200, content=zip_bytes, headers={"Content-Length": str(len(zip_bytes))})
        return httpx.Response(200, content=gguf_bytes, headers={"Content-Length": str(len(gguf_bytes))})

    progress_events: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        bundle = await download_offline_assets(
            manifest,
            "vram_4gb",
            "cpu",
            runtime_dir=tmp_path / "runtime",
            models_dir=tmp_path / "models",
            staging_dir=tmp_path / "staging",
            progress_cb=lambda p: progress_events.append(p),
            http_client=client,
        )

    assert Path(bundle["exe_path"]).read_bytes() == b"mock-llama-exe"
    assert Path(bundle["model_path"]).read_bytes() == gguf_bytes
    assert len(progress_events) >= 2


@pytest.mark.asyncio
async def test_builtin_offline_uses_json_schema_response_format():
    llm = get_chat_model(
        execution_mode="builtin_offline",
        model_name="qwen-test",
        api_key="local-secret",
        port=19191,
    )
    assert is_builtin_offline_llm(llm) is True

    captured_kwargs: Dict[str, Any] = {}

    class _BoundFake:
        async def ainvoke(self, messages):
            return AIMessage(content='{"exact_problem":"Audio broken","evidence_required":["Check Audiosrv"],"search_queries":[]}')

    orig_bind = llm.bind

    def _spy_bind(**kwargs):
        captured_kwargs.update(kwargs)
        return _BoundFake()

    object.__setattr__(llm, "bind", _spy_bind)
    try:
        res = await invoke_structured_json(
            llm,
            backend_nodes.InitiatorPlan,
            [HumanMessage(content="test")],
        )
    finally:
        object.__setattr__(llm, "bind", orig_bind)

    assert res.exact_problem == "Audio broken"
    assert captured_kwargs["response_format"]["type"] == "json_object"
    assert "schema" in captured_kwargs["response_format"]


@pytest.mark.asyncio
async def test_server_wires_builtin_offline_llama_manager(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "offline_srv.db"
    db_mgr = DatabaseManager(db_path)
    db_mgr.initialize()
    db_mgr.set_config("execution_mode", "builtin_offline")
    db_mgr.set_config("selected_model", "Qwen3.5-4B-GGUF-GSQ")

    server = FixAIServer(
        db_path=db_path,
        ipc_secret_path=tmp_path / ".ipc_secret",
        port=0,
        mock_mode=False,
    )

    async def _fake_start(**_kwargs):
        server.llama_manager.port = 18888
        server.llama_manager.api_key = "random-local-key"
        server.llama_manager.process = type("_P", (), {"poll": lambda self: None, "terminate": lambda self: None})()
        return LlamaLaunchResult(
            ok=True,
            port=18888,
            api_key="random-local-key",
            base_url="http://127.0.0.1:18888/v1",
            active_backend="cpu",
        )

    monkeypatch.setattr(server, "_start_offline_llama_from_db", _fake_start)
    await server.aconfigure_llm_from_db()
    assert server.runtime_deps.llm is not None
    assert is_builtin_offline_llm(server.runtime_deps.llm) is True
    await server.stop()


# ---------------------------------------------------------------------------
# 3, 4 & 5. Graph Topology, Fan-Out Cap <= 3, Steering & Hypothesis Limit Hit
# ---------------------------------------------------------------------------


def test_graph_topology_has_evidence_subgraph_without_barrier_and_caps_fanout():
    compiled = backend_graph.build_troubleshooter_graph()
    graph_repr = compiled.get_graph()
    assert "Evidence_SubGraph" in graph_repr.nodes
    assert "evidence_complete" not in graph_repr.nodes

    state = TroubleshooterState(
        thread_id="fanout-cap",
        evidence_required=[f"Task {i}" for i in range(5)],
        web_search_enabled=False,
    )
    sends = backend_graph.init_to_web_evid(state)
    assert isinstance(sends, list)
    assert len(sends) == 3
    assert all(s.node == "Evidence_SubGraph" for s in sends)


@pytest.mark.asyncio
async def test_steering_reject_solution_after_pause_at_security_auditor(tmp_path: Path):
    db_path = tmp_path / "steer_late.db"
    deps = backend_nodes.RuntimeDependencies(
        mock_mode=True,
        auto_approve_verification=True,
        session_base_dir=tmp_path,
    )

    async with backend_graph.open_checkpointer(db_path) as checkpointer:
        compiled = backend_graph.build_troubleshooter_graph(checkpointer=checkpointer)
        runner = GraphRunner(compiled)
        initial = TroubleshooterState(
            thread_id="steer-sec",
            user_message="No sound from speakers",
            web_search_enabled=False,
        ).model_dump()

        # Pause right when security_auditor completes
        async def _stop_on_sec(ev_type: str, payload: Dict[str, Any]) -> None:
            if ev_type == "node_complete" and payload.get("node") == "script_generation":
                runner.request_stop()

        runner.on_event = _stop_on_sec
        paused = await runner.run(initial, thread_id="steer-sec", runtime_deps=deps)
        assert paused.status == "paused"
        assert paused.paused_node == "security_auditor"

        await runner.apply_conversation_delta(
            "steer-sec",
            ConversationDelta(
                reject_current_solution=True,
                reject_reason="Do not touch Audiosrv registry",
                suggested_solutions=["Restart Windows Audio Endpoint Builder"],
            ),
        )
        runner.clear_stop()
        runner.on_event = None
        resumed = await runner.run(None, thread_id="steer-sec", runtime_deps=deps)

    assert resumed.status == "completed"
    assert "solution_generation" in resumed.visited_nodes
    assert resumed.final_state["current_solution"] == "Restart Windows Audio Endpoint Builder"


@pytest.mark.asyncio
async def test_hypothesis_limit_hit_pauses_and_resumes_after_extension(tmp_path: Path):
    db_path = tmp_path / "hyp_limit.db"
    deps = backend_nodes.RuntimeDependencies(
        mock_mode=True,
        auto_approve_verification=True,
        session_base_dir=tmp_path,
    )

    async with backend_graph.open_checkpointer(db_path) as checkpointer:
        compiled = backend_graph.build_troubleshooter_graph(checkpointer=checkpointer)
        runner = GraphRunner(compiled)
        initial = TroubleshooterState(
            thread_id="hyp-limit",
            user_message="No sound",
            hypothesis_tries=backend_nodes.BASE_MAX_HYPOTHESIS_TRIES,
            web_search_enabled=False,
        ).model_dump()

        paused = await runner.run(initial, thread_id="hyp-limit", runtime_deps=deps)
        assert paused.status == "paused"
        assert paused.paused_node == "hypothesis_limit_hit"

        # Extend tries via delta and resume from hypothesis_generation
        await runner.apply_conversation_delta(
            "hyp-limit",
            ConversationDelta(increase_max_hypothesis_tries=2),
            as_node="hypothesis_generation",
        )
        runner.clear_stop()
        resumed = await runner.run(None, thread_id="hyp-limit", runtime_deps=deps)

    assert resumed.status == "completed"
    assert resumed.final_state["hypothesis_tries"] == backend_nodes.BASE_MAX_HYPOTHESIS_TRIES + 1


# ---------------------------------------------------------------------------
# 6. Rollback Infeasible Pause & yes_reply Mapping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rollback_infeasible_pauses_and_yes_reply_proceeds(tmp_path: Path, monkeypatch):
    async def _infeasible_collector(state, config):
        return {
            "rollback_feasible": False,
            "pre_repair_snapshot": {"tier": "surgical", "captured": False},
            "ready_to_pause": False,
            "paused_node": None,
        }

    monkeypatch.setattr(backend_nodes, "rollback_info_collector", _infeasible_collector)

    server = FixAIServer(
        db_path=tmp_path / "rb_inf.db",
        ipc_secret_path=tmp_path / ".ipc_secret",
        port=0,
        runtime_deps=backend_nodes.RuntimeDependencies(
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
            await ws.send(WSEnvelope(type="start", payload={"problem": "No audio"}).model_dump_json())

            deadline = asyncio.get_running_loop().time() + 10.0
            q_env = None
            while asyncio.get_running_loop().time() < deadline:
                env = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
                events.append(env)
                if env.type == "agent_question" and env.payload.get("id") == "rollback_infeasible":
                    q_env = env
                    break
            assert q_env is not None

            await ws.send(
                WSEnvelope(
                    type="yes_reply",
                    request_id="yes-rb-1",
                    payload={"question_id": "rollback_infeasible"},
                ).model_dump_json()
            )

            end_env = None
            while asyncio.get_running_loop().time() < deadline + 5.0:
                env = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
                events.append(env)
                if env.type == "session_end":
                    end_env = env
                    break
            assert end_env is not None
            assert end_env.payload["success"] is True
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 7 & 8. 3-Tier Rollback, Tier 2 In-Process, Lock Retry & Session Delete Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier2_in_process_health_gate_and_lock_retry(tmp_path: Path):
    attempts = 0

    async def _lock_then_ok(cmd, env, phase_index, timeout):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return (1, "", "The process cannot access the file because it is being used by another process.")
        return (0, "Recovered", "")

    res = await run_phase_with_lock_retry(
        ["powershell.exe", "-Command", "Write-Output ok"],
        subprocess_executor=_lock_then_ok,
        backoff_delays=(0.01, 0.01, 0.01),
    )
    assert res.exit_code == 0
    assert attempts == 3

    rb_ran = False

    async def _tier2_fail_exec(cmd, env, phase_index, timeout):
        nonlocal rb_ran
        script = cmd[-1]
        if "Resolve-DnsName" in script:
            return (99, "", "DNS resolution check failed")
        if "Set-Service" in script:
            rb_ran = True
            return (0, "Rolled back in-process", "")
        return (0, "OK", "")

    ok, health_res, rb_out = await run_tier2_health_gate_and_rollback(
        phase_index=1,
        total_phases=1,
        rollback_code="Set-Service -Name Audiosrv -StartupType Disabled",
        session_dir=tmp_path,
        subprocess_executor=_tier2_fail_exec,
    )
    assert ok is False
    assert health_res.exit_code == 99
    assert rb_ran is True
    assert rb_out is not None and rb_out["succeeded"] is True and rb_out["in_process_watchdog"] is True


def test_delete_session_removes_session_and_staging_dirs(tmp_path: Path):
    db_mgr = DatabaseManager(tmp_path / "del.db")
    db_mgr.initialize()
    db_mgr.create_session("sess-del-1", "Test", "mock", "mock")
    s_dir = tmp_path / "sessions" / "sess-del-1"
    t3_dir = tmp_path / "pd" / "staging" / "sess-del-1"
    s_dir.mkdir(parents=True, exist_ok=True)
    t3_dir.mkdir(parents=True, exist_ok=True)
    (s_dir / "log.txt").write_text("log", encoding="utf-8")
    (t3_dir / "driver.inf").write_text("inf", encoding="utf-8")

    assert db_mgr.delete_session("sess-del-1", session_base_dir=tmp_path, program_data_dir=tmp_path / "pd") is True
    assert not s_dir.exists()
    assert not t3_dir.exists()


def test_phase_txt_wrapper_generation():
    ps = "function Invoke-Phase1 {\n  exit 100\n}\nfunction Invoke-Phase2 {\n  exit 0\n}"
    wrapped = backend_nodes.split_script_into_phases(
        ps,
        ["Phase 1", "Phase 2"],
        session_dir=Path("C:/Temp/sess"),
        use_phase_txt_wrapper=True,
    )
    assert len(wrapped) == 2
    assert "Invoke-WithLockRetry" in wrapped[0]
    assert "phase.txt" in wrapped[0]
    assert "Invoke-Phase$__phaseNum" in wrapped[0]


# ---------------------------------------------------------------------------
# 9, 10 & 12. Crash-Lock UI Prompt, Recurring models.dev, WS Protocol Events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_crash_lock_prompts_and_reconciles_over_ws(tmp_path: Path):
    db_path = tmp_path / "crash_ui.db"
    db_mgr = DatabaseManager(db_path)
    db_mgr.initialize()
    db_mgr.create_session("orphaned-ui-1", "Audio crash", "mock", "mock", status="active")

    server = FixAIServer(
        db_path=db_path,
        ipc_secret_path=tmp_path / ".ipc_secret",
        port=0,
        runtime_deps=backend_nodes.RuntimeDependencies(mock_mode=True, session_base_dir=tmp_path),
        mock_mode=True,
    )
    port = await server.start()
    try:
        async with connect(
            f"ws://127.0.0.1:{port}",
            additional_headers={"Authorization": f"Bearer {server.token}"},
        ) as ws:
            q_env = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
            assert q_env.type == "agent_question"
            assert q_env.payload["id"] == "crash_lock:orphaned-ui-1"

            await ws.send(
                WSEnvelope(
                    type="reconcile_session",
                    request_id="rec-1",
                    payload={"thread_id": "orphaned-ui-1", "action": "archive"},
                ).model_dump_json()
            )
            end_env = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
            assert end_env.type == "session_end"
            assert db_mgr.get_active_session() is None
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_models_dev_background_refresh_starts_and_stops(tmp_path: Path, monkeypatch):
    mgr = ModelsDevManager(cache_path=tmp_path / "m.json", fallback_path=Path("iteration_2/config/models.dev.fallback.json"))
    calls = 0

    async def _fake_aget(force_refresh: bool = False):
        nonlocal calls
        calls += 1
        return type("_R", (), {"catalog": {}, "source": "fallback"})()

    monkeypatch.setattr(mgr, "aget_catalog", _fake_aget)
    task = await mgr.start_background_refresh(interval_seconds=3600)
    await asyncio.sleep(0.05)
    assert calls >= 1
    mgr.stop_background_refresh()
    await asyncio.sleep(0.01)
    assert task.cancelled() or task.done()


@pytest.mark.asyncio
async def test_ws_emits_per_node_start_idle_config_and_terms_timestamp(tmp_path: Path):
    server = FixAIServer(
        db_path=tmp_path / "proto.db",
        ipc_secret_path=tmp_path / ".ipc_secret",
        port=0,
        runtime_deps=backend_nodes.RuntimeDependencies(
            mock_mode=True,
            auto_approve_verification=True,
            session_base_dir=tmp_path,
        ),
        mock_mode=True,
    )
    port = await server.start()
    try:
        async with connect(
            f"ws://127.0.0.1:{port}",
            additional_headers={"Authorization": f"Bearer {server.token}"},
        ) as ws:
            await ws.send(
                WSEnvelope(
                    type="save_onboarding_config",
                    request_id="cfg-1",
                    payload={
                        "theme": "grey",
                        "terms_accepted": True,
                        "mode": "external_local",
                        "model": "qwen2.5-coder:7b",
                        "base_url": "http://localhost:11434/v1",
                        "web_search_enabled": False,
                    },
                ).model_dump_json()
            )
            cfg_env = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
            assert cfg_env.type == "status_change"
            assert cfg_env.payload["status"] == "idle"
            assert server.db_manager.get_config("terms_accepted_at") is not None
            assert server.db_manager.get_config("terms_version") == "1.0"

            await ws.send(
                WSEnvelope(type="start", payload={"problem": "No audio"}).model_dump_json()
            )
            seen_node_starts: List[str] = []
            seen_categories: List[str] = []
            deadline = asyncio.get_running_loop().time() + 10.0
            while asyncio.get_running_loop().time() < deadline:
                env = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if env.type == "node_start":
                    seen_node_starts.append(env.payload["node"])
                elif env.type == "evidence_update":
                    seen_categories.append(env.payload.get("category", ""))
                elif env.type == "session_end":
                    break
            assert "intake" in seen_node_starts
            assert "hypothesis_generation" in seen_node_starts
            assert "script_runner" in seen_node_starts
            assert "user_fact" in seen_categories
            assert "evidence" in seen_categories
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 14, 15 & 16. Electron & UI Contract Verification
# ---------------------------------------------------------------------------


def test_electron_and_ui_drift_contracts():
    root = Path(__file__).resolve().parent.parent / "iteration_2" / "electron"

    main_js = (root / "main.js").read_text(encoding="utf-8")
    assert "os.totalmem()" in main_js
    assert "WM_QUERYENDSESSION" in main_js
    assert "taskkill" in main_js
    assert "set_theme" in main_js

    builder = json.loads((root / "electron-builder.json").read_text(encoding="utf-8"))
    extra_tos = [e["to"] for e in builder["extraResources"]]
    assert "python" in extra_tos and "python/Lib/site-packages" in extra_tos

    onb_html = (root / "onboarding" / "onboarding.html").read_text(encoding="utf-8")
    assert "btn-download-offline" in onb_html
    assert "offline-progress-bar" in onb_html
    assert "offline-storage-dir" in onb_html

    workbench_js = (root / "renderer" / "workbench.js").read_text(encoding="utf-8")
    assert "step-spinner" in workbench_js and "▼ expand" in workbench_js

    hyp_js = (root / "renderer" / "hypotheses.js").read_text(encoding="utf-8")
    for badge in ("[✗ Rejected]", "[✗ Failed]", "[✓ Succeeded]", "[● Under Process]", "[⏭ Queued]"):
        assert badge in hyp_js

    col_js = (root / "renderer" / "collected-info.js").read_text(encoding="utf-8")
    assert "web_search" in col_js and "user_fact" in col_js and "collapsed" in col_js

    tut_js = (root / "renderer" / "tutorial.js").read_text(encoding="utf-8")
    assert "getBoundingClientRect" in tut_js and "tutorial-spotlight" in tut_js

    settings_js = (root / "renderer" / "settings.js").read_text(encoding="utf-8")
    assert "btn-check-model" in settings_js
    assert "delete_api_key" in settings_js
    assert "https://tavily.com" in settings_js
    assert "link-privacy-policy" in settings_js

    app_js = (root / "renderer" / "app.js").read_text(encoding="utf-8")
    assert "onUpdateStatus" in app_js
    assert 'case "close_warning"' in app_js


# ---------------------------------------------------------------------------
# 17. 2026-12-05 Drift Fixes Regression Tests
# ---------------------------------------------------------------------------


def test_offline_manifest_normalized_tier_and_fallback_guidance(tmp_path: Path):
    mgr = OfflineManifestManager(
        manifest_url="http://127.0.0.1:9/nonexistent.json",
        signature_url="http://127.0.0.1:9/nonexistent.json.sig",
        cache_dir=tmp_path / "cache",
        timeout_seconds=0.2,
    )
    loaded = mgr.fetch_and_verify()
    assert loaded.source == "fallback"
    assert loaded.verified is True
    assert loaded.guidance == NETWORK_RETRY_GUIDANCE

    tier = mgr.get_tier(loaded.manifest, "vram_4gb")
    assert tier is not None
    assert "quant" in tier and isinstance(tier["quant"], str) and tier["quant"]
    assert "min_ram_gb" in tier and int(tier["min_ram_gb"]) >= 16
    assert "context" in tier and int(tier["context"]) > 0


@pytest.mark.asyncio
async def test_download_offline_assets_stages_preferred_fallback_and_cpu_runtimes(tmp_path: Path):
    # Create fake runtime zip archives for cuda, vulkan, and cpu + model gguf
    def make_zip(inner_name: str, payload: bytes) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(inner_name, payload)
        return buf.getvalue()

    cuda_main_bytes = make_zip("llama-server.exe", b"cuda-exe")
    cuda_rt_bytes = make_zip("cudart64_12.dll", b"cudart")
    vulkan_bytes = make_zip("vulkan-helper.dll", b"vulkan")
    cpu_bytes = make_zip("llama-cpu.dll", b"cpu")
    model_bytes = b"GGUF" + b"\x00" * 64

    url_map = {
        "https://example.invalid/cuda-main.zip": cuda_main_bytes,
        "https://example.invalid/cudart.zip": cuda_rt_bytes,
        "https://example.invalid/vulkan.zip": vulkan_bytes,
        "https://example.invalid/cpu.zip": cpu_bytes,
        "https://example.invalid/model.gguf": model_bytes,
    }
    manifest = {
        "tiers": {
            "vram_4gb": {
                "model": "qwen2.5-3b",
                "sha256": hashlib.sha256(model_bytes).hexdigest(),
                "size_bytes": len(model_bytes),
                "urls": ["https://example.invalid/model.gguf"],
                "context": 8192,
                "server_args": ["-c", "8192", "--flash-attn", "on"],
            }
        },
        "llama.cpp": {
            "assets": {
                "cuda": {
                    "main": {
                        "url": "https://example.invalid/cuda-main.zip",
                        "sha256": hashlib.sha256(cuda_main_bytes).hexdigest(),
                        "size": len(cuda_main_bytes),
                    },
                    "cudart": {
                        "url": "https://example.invalid/cudart.zip",
                        "sha256": hashlib.sha256(cuda_rt_bytes).hexdigest(),
                        "size": len(cuda_rt_bytes),
                    },
                },
                "vulkan": {
                    "url": "https://example.invalid/vulkan.zip",
                    "sha256": hashlib.sha256(vulkan_bytes).hexdigest(),
                    "size": len(vulkan_bytes),
                },
                "cpu": {
                    "url": "https://example.invalid/cpu.zip",
                    "sha256": hashlib.sha256(cpu_bytes).hexdigest(),
                    "size": len(cpu_bytes),
                },
            }
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in url_map:
            return httpx.Response(200, content=url_map[url])
        return httpx.Response(404)

    runtime_dir = tmp_path / "runtime"
    models_dir = tmp_path / "models"
    staging_dir = tmp_path / "staging"

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await download_offline_assets(
            manifest,
            tier_id="vram_4gb",
            backend="cuda",
            fallback_backend="vulkan",
            runtime_dir=runtime_dir,
            models_dir=models_dir,
            staging_dir=staging_dir,
            http_client=client,
        )

    assert res["staged_backends"] == ["cuda", "vulkan", "cpu"]
    assert (runtime_dir / "llama-server.exe").is_file()
    assert (runtime_dir / "vulkan-helper.dll").is_file()
    assert (runtime_dir / "llama-cpu.dll").is_file()
    assert (models_dir / "active_model.gguf").read_bytes() == model_bytes


def test_llama_manager_build_launch_command_consumes_extra_server_args(tmp_path: Path):
    mgr = LlamaManager(runtime_dir=tmp_path, models_dir=tmp_path, staging_dir=tmp_path)
    cmd = mgr.build_launch_command(
        tmp_path / "llama-server.exe",
        tmp_path / "model.gguf",
        8123,
        "secret",
        ngl=99,
        context_size=16384,
        extra_server_args=["-c", "4096", "-ngl", "0", "--flash-attn", "on", "--no-warmup"],
    )
    assert cmd.count("-c") == 1
    assert cmd[cmd.index("-c") + 1] == "16384"
    assert cmd.count("-ngl") == 1
    assert "--flash-attn" in cmd and "on" in cmd
    assert "--no-warmup" in cmd


@pytest.mark.asyncio
async def test_web_search_emits_ui_notice_and_hypothesis_more_info_clears_pause(tmp_path: Path):
    notices: List[str] = []

    async def _notice(msg: str) -> None:
        notices.append(msg)

    async def _failing_search(query: str, key: str) -> str:
        raise RuntimeError("network offline")

    deps = backend_nodes.RuntimeDependencies(
        tavily_search_fn=_failing_search,
        ui_notice_fn=_notice,
        session_base_dir=tmp_path,
        mock_mode=False,
    )
    ws_out = await backend_nodes.web_search(
        {"query": "windows audio crash", "parallel_search_id": "ws-1", "web_search_enabled": True},
        {"configurable": {"deps": deps, "thread_id": "t-ws"}},
    )
    assert ws_out == {"web_search_results": []}
    assert len(notices) == 1
    assert "Tavily web search unavailable" in notices[0]

    class _MoreInfoLLM:
        def with_structured_output(self, schema):
            class _Bound:
                async def ainvoke(self, messages, **kwargs):
                    return schema(
                        needs_more_info=True,
                        current_hypothesis=None,
                        extra_evidence_tasks=["Check AudioEndpointBuilder service"],
                        extra_search_queries=["AudioEndpointBuilder stopped"],
                    )

            return _Bound()

    hyp_deps = backend_nodes.RuntimeDependencies(
        llm=_MoreInfoLLM(),
        session_base_dir=tmp_path,
        mock_mode=False,
    )
    st = TroubleshooterState(
        thread_id="t-hyp",
        problem_description="No sound",
        exact_problem="Audio service fails",
        ready_to_pause=True,
        paused_node="hypothesis_generation",
        web_search_enabled=True,
    )
    hyp_out = await backend_nodes.hypothesis_generation(
        st, {"configurable": {"deps": hyp_deps, "thread_id": "t-hyp"}}
    )
    assert hyp_out["hypothesis_phase"] == HypothesisPhase.INFO_GATHERING
    assert hyp_out["ready_to_pause"] is False
    assert hyp_out["paused_node"] is None


def test_agent_logger_writes_redacted_agent_log(tmp_path: Path):
    log_dir = tmp_path / "logs"
    logger = setup_agent_logger(log_dir)
    assert logger is not None
    log_agent_event("INFO", "Using key sk-1234567890abcdef1234 and tvly-abcdef1234567890")
    for h in logger.handlers:
        h.flush()
    content = (log_dir / "agent.log").read_text(encoding="utf-8")
    assert "sk-1234567890" not in content
    assert "tvly-abcdef1234" not in content
    assert "[REDACTED]" in content


@pytest.mark.asyncio
async def test_server_rpcs_detect_external_upgrade_cpu_retry_terms_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = tmp_path / "srv_drift.db"
    server = FixAIServer(
        db_path=db_path,
        ipc_secret_path=tmp_path / ".ipc_secret",
        host="127.0.0.1",
        port=0,
        runtime_deps=backend_nodes.RuntimeDependencies(
            mock_mode=True,
            auto_approve_verification=True,
            session_base_dir=tmp_path,
        ),
        mock_mode=True,
    )
    db = server.db_manager
    db.set_config("onboarding_completed", "1")
    db.set_config("execution_mode", "builtin_offline")
    db.set_config("terms_accepted_at", "2025-01-01T00:00:00Z")
    db.set_config("terms_version", "1.0")
    model_file = tmp_path / "models" / "active_model.gguf"
    model_file.parent.mkdir(parents=True, exist_ok=True)
    model_file.write_bytes(b"OLD_GGUF")
    exe_file = tmp_path / "runtime" / "llama-server.exe"
    exe_file.parent.mkdir(parents=True, exist_ok=True)
    exe_file.write_bytes(b"FAKE_EXE")
    db.set_config("offline_model_path", str(model_file))
    db.set_config("offline_models_dir", str(model_file.parent))

    # Mock external server detection
    async def _fake_detect():
        return [{"name": "Ollama", "url": "http://127.0.0.1:11434/v1", "models": ["llama3.1:8b"]}]

    monkeypatch.setattr(server.external_llm_manager, "adetect_running_servers", _fake_detect)

    # Track calls to start_with_fallback + safe_replace_model
    cpu_calls: List[str] = []

    async def _fake_start(
        preferred_backend_override: Optional[str] = None,
        model_path_override: Optional[str] = None,
        **kwargs,
    ) -> LlamaLaunchResult:
        chosen = preferred_backend_override or "cpu"
        cpu_calls.append(chosen)
        server.llama_manager.port = 18080
        server.llama_manager.api_key = "k"
        server.llama_manager.active_model_path = model_file
        server.llama_manager.process = type("Proc", (), {"poll": lambda self: None})()
        return LlamaLaunchResult(ok=True, active_backend=chosen, port=18080, api_key="k")

    monkeypatch.setattr(server, "_start_offline_llama_from_db", _fake_start)
    async def _fake_dl(urls, dest: Path, sha, **kw):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"NEW_GGUF")
        return dest

    monkeypatch.setattr("backend.server.download_and_verify_file", _fake_dl)

    # Mock manifest + LlamaManager launch & smoke test for upgrade_offline_model
    new_bytes = b"NEW_GGUF"
    new_sha = hashlib.sha256(new_bytes).hexdigest()
    monkeypatch.setattr(
        server.offline_manifest_manager,
        "afetch_and_verify",
        lambda: asyncio.sleep(
            0,
            result=type(
                "M",
                (),
                {
                    "manifest": {
                        "tiers": {
                            "vram_8gb": {
                                "model": "qwen2.5-7b",
                                "sha256": new_sha,
                                "size_bytes": len(new_bytes),
                                "urls": ["https://example.invalid/new.gguf"],
                                "context": 8192,
                                "server_args": ["--flash-attn", "on"],
                            }
                        }
                    },
                    "source": "remote",
                    "verified": True,
                    "guidance": None,
                },
            )(),
        ),
    )
    monkeypatch.setattr(
        LlamaManager,
        "start_with_fallback",
        lambda self, *a, **kw: asyncio.sleep(
            0, result=LlamaLaunchResult(ok=True, active_backend="cpu", port=18081, api_key="k2")
        ),
    )
    monkeypatch.setattr(LlamaManager, "stop", lambda self: None)
    monkeypatch.setattr(
        "backend.server.arun_smoke_test",
        lambda **kw: asyncio.sleep(
            0, result=type("S", (), {"ok": True, "latency_ms": 5.0, "response_preview": "OK", "error": None})()
        ),
    )
    monkeypatch.setattr(
        "backend.server.get_default_staging_dir",
        lambda: tmp_path / "staging",
    )

    port = await server.start()
    try:
        async with connect(
            f"ws://127.0.0.1:{port}",
            additional_headers={"Authorization": f"Bearer {server.token}"},
        ) as ws:
            # 1. detect_external_servers
            await ws.send(
                WSEnvelope(type="detect_external_servers", payload={}, request_id="r1").model_dump_json()
            )
            env1 = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
            assert env1.type == "external_servers"
            assert env1.payload["servers"][0]["name"] == "Ollama"

            # 2. save_onboarding_config preserves existing terms_accepted_at
            await ws.send(
                WSEnvelope(
                    type="save_onboarding_config",
                    payload={"mode": "builtin_offline", "terms_accepted": True, "terms_version": "1.0"},
                    request_id="r2",
                ).model_dump_json()
            )
            _ = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
            assert db.get_config("terms_accepted_at") == "2025-01-01T00:00:00Z"

            # 3. yes_reply for offline_fallback_failed triggers CPU retry
            await ws.send(
                WSEnvelope(
                    type="yes_reply",
                    payload={"question_id": "offline_fallback_failed"},
                    request_id="r3",
                ).model_dump_json()
            )
            env3 = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
            assert env3.type == "chat_reply", f"Unexpected env3: {env3.model_dump()}"
            assert "CPU fallback" in env3.payload["text"]
            assert cpu_calls == ["cpu"]
            _ = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))

            # 4. upgrade_offline_model performs safe_replace_model
            await ws.send(
                WSEnvelope(
                    type="upgrade_offline_model",
                    payload={"tier_id": "vram_8gb", "storage_dir": str(model_file.parent)},
                    request_id="r4",
                ).model_dump_json()
            )
            final_upg = None
            for _ in range(10):
                m = WSEnvelope.model_validate_json(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if m.type == "offline_download_result":
                    final_upg = m
                    break
            assert final_upg is not None and final_upg.payload["ok"] is True, final_upg
            assert model_file.read_bytes() == new_bytes

            # 5. shutdown sets _shutdown_event cleanly
            await ws.send(WSEnvelope(type="shutdown", payload={}, request_id="r5").model_dump_json())
            await asyncio.wait_for(server._shutdown_event.wait(), timeout=2.0)
            assert server._shutdown_event.is_set()
    finally:
        await server.stop()


def test_2026_12_05_electron_and_ui_drift_contracts():
    root = Path(__file__).resolve().parent.parent / "iteration_2" / "electron"

    main_js = (root / "main.js").read_text(encoding="utf-8")
    assert "terminateBackendGracefully" in main_js
    assert "app.log" in main_js
    assert "redactSecrets" in main_js

    pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
    assert "prepare_python.ps1" in pkg["scripts"]["prebuild"]
    assert (root / "prepare_python.ps1").is_file()
    assert (root.parent / "python" / ".gitkeep").is_file()

    onb_js = (root / "onboarding" / "onboarding.js").read_text(encoding="utf-8")
    assert "detect_external_servers" in onb_js
    assert "offline_manifest_guidance" in onb_js

    idx_html = (root / "renderer" / "index.html").read_text(encoding="utf-8")
    assert "set-mode-offline-opt" in idx_html
    assert "btn-detect-external" in idx_html
    assert "btn-upgrade-offline-model" in idx_html
    assert "theme-preview-card" in idx_html

    settings_js = (root / "renderer" / "settings.js").read_text(encoding="utf-8")
    assert "upgrade_offline_model" in settings_js
    assert "${mode}:${provider}" in settings_js

    hyp_js = (root / "renderer" / "hypotheses.js").read_text(encoding="utf-8")
    assert "expandHyp && h.solutions.length > 0" in hyp_js

    app_js = (root / "renderer" / "app.js").read_text(encoding="utf-8")
    assert "p.step_key || p.node" in app_js
    assert "p.details || p.result_summary" in app_js


def test_dev_v1_isolated_storage_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from backend.db import get_app_data_dir, get_default_db_path, get_program_data_dir
    from backend.llama_manager import (
        get_default_models_dir,
        get_default_runtime_dir,
        get_default_staging_dir,
    )
    from backend.models_dev_manager import get_default_cache_path
    from backend.offline_manifest_verifier import get_default_manifest_cache_dir
    from backend.runner import get_session_dir
    from backend.server import get_default_ipc_secret_path

    repo_root = Path(__file__).resolve().parent.parent
    expected_root = repo_root / "dev-v-1"

    monkeypatch.delenv("FIXAI_STORAGE_DIR", raising=False)
    assert get_app_data_dir() == expected_root
    assert get_program_data_dir() == expected_root
    assert get_default_db_path() == expected_root / "fixai.db"
    assert get_default_models_dir() == expected_root / "models"
    assert get_default_runtime_dir() == expected_root / "runtime"
    assert get_default_staging_dir() == expected_root / "staging"
    assert get_default_manifest_cache_dir() == expected_root / "manifests"
    assert get_default_cache_path() == expected_root / "models.dev.json"
    assert get_session_dir("sess-1") == expected_root / "sessions" / "sess-1"
    assert get_default_ipc_secret_path() == expected_root / ".ipc_secret"
    assert backend_nodes.get_program_data_staging_dir(
        "sess-1", backend_nodes.RuntimeDependencies()
    ) == expected_root / "staging" / "sess-1"

    custom_dir = tmp_path / "custom-dev"
    monkeypatch.setenv("FIXAI_STORAGE_DIR", str(custom_dir))
    assert get_app_data_dir() == custom_dir
    assert get_default_db_path() == custom_dir / "fixai.db"
    assert get_default_ipc_secret_path() == custom_dir / ".ipc_secret"

    main_js = (repo_root / "iteration_2" / "electron" / "main.js").read_text(encoding="utf-8")
    assert "dev-v-1" in main_js
    assert "FIXAI_STORAGE_DIR" in main_js
    assert 'app.setPath("userData"' in main_js
