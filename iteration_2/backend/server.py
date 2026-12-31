"""Authenticated local WebSocket IPC server for FixAI (`ws://127.0.0.1:<dynamic-port>`)."""

import asyncio
from datetime import datetime, timezone
from http import HTTPStatus
import hmac
import json
import os
from pathlib import Path
import secrets
import sys
from typing import Any, Dict, Optional, Set
import uuid

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.http11 import Request, Response

from backend.conversation_handler import ConversationHandler
from backend.credentials import delete_api_key, get_api_key, get_masked_key, write_api_key
from backend.db import DatabaseManager, get_default_db_path
from backend.external_llm_manager import (
    ExternalLLMManager,
    is_loopback_host,
    validate_outbound_url,
)
from backend.graph import build_troubleshooter_graph, open_checkpointer
from backend.hardware import detect_hardware
from backend.llama_manager import (
    LlamaManager,
    get_default_models_dir,
    get_default_runtime_dir,
    get_default_staging_dir,
    get_program_data_dir,
)
from backend.llm_factory import (
    SmokeTestResult,
    arun_smoke_test,
    arun_tavily_smoke_test,
    get_chat_model,
)
from backend.models_dev_manager import ModelsDevManager, filter_text_catalog
from backend.nodes import RuntimeDependencies
from backend.offline_manifest_verifier import (
    OfflineManifestManager,
    calculate_upgrade_storage,
    download_and_verify_file,
    download_offline_assets,
)
from backend.protocol import (
    DeleteApiKeyPayload,
    DownloadOfflineAssetsPayload,
    IntakeChatPayload,
    NODE_DISPLAY_NAMES,
    NoReplyPayload,
    ReconcileSessionPayload,
    SERVER_EVENT_AGENT_QUESTION,
    SERVER_EVENT_CATALOG_DATA,
    SERVER_EVENT_CHAT_REPLY,
    SERVER_EVENT_CLOSE_STATUS,
    SERVER_EVENT_CLOSE_WARNING,
    SERVER_EVENT_ERROR,
    SERVER_EVENT_EVIDENCE_UPDATE,
    SERVER_EVENT_EXTERNAL_SERVERS,
    SERVER_EVENT_HARDWARE_INFO,
    SERVER_EVENT_HYPOTHESIS_UPDATE,
    SERVER_EVENT_NODE_COMPLETE,
    SERVER_EVENT_NODE_START,
    SERVER_EVENT_OFFLINE_DOWNLOAD_PROGRESS,
    SERVER_EVENT_OFFLINE_DOWNLOAD_RESULT,
    SERVER_EVENT_OFFLINE_MODEL_UPDATE_STATUS,
    SERVER_EVENT_PAUSED,
    SERVER_EVENT_REBOOT_REQUIRED,
    SERVER_EVENT_RESUMED,
    SERVER_EVENT_SESSION_END,
    SERVER_EVENT_SESSION_STATE_SYNC,
    SERVER_EVENT_SESSIONS_LIST,
    SERVER_EVENT_SETTINGS_DATA,
    SERVER_EVENT_SMOKE_TEST_RESULT,
    SERVER_EVENT_SOLUTION_UPDATE,
    SERVER_EVENT_STATUS_CHANGE,
    SaveOnboardingConfigPayload,
    SaveWebSearchSettingsPayload,
    SequenceCounter,
    SetThemePayload,
    SmokeTestPayload,
    StartPayload,
    SyncSessionStatePayload,
    UpgradeOfflineModelPayload,
    UserMessagePayload,
    WSEnvelope,
    YesReplyPayload,
)
from backend.runner import (
    GraphRunner,
    RunnerOutcome,
    build_powershell_command,
    get_session_dir,
    initiate_reboot_handshake,
    log_agent_event,
    prepare_post_reboot_resume,
    resolve_app_executable,
    restrict_administrators_acl,
    run_phase_with_watchdog,
    setup_agent_logger,
    unregister_reboot_task,
)
from backend.state import ConversationDelta, TroubleshooterState


def get_default_ipc_secret_path() -> Path:
    """Return %ProgramData%\\FixAI\\.ipc_secret."""
    return get_program_data_dir() / ".ipc_secret"


def _restrict_secret_acl(path: Path) -> None:
    """Best-effort restriction of .ipc_secret to Administrators and SYSTEM on Windows."""
    restrict_administrators_acl(path, is_dir=False)


class FixAIServer:
    """Hosts FixAI's WebSocket IPC server and coordinates GraphRunner + ConversationHandler."""

    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        ipc_secret_path: Optional[Path] = None,
        host: str = "127.0.0.1",
        port: int = 0,
        runtime_deps: Optional[RuntimeDependencies] = None,
        mock_mode: bool = False,
        resume_thread_id: Optional[str] = None,
        reboot_dry_run: Optional[bool] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else get_default_db_path()
        self.ipc_secret_path = (
            Path(ipc_secret_path) if ipc_secret_path is not None else get_default_ipc_secret_path()
        )
        self.host = host
        self.requested_port = port
        self.bound_port: Optional[int] = None

        self.token = secrets.token_urlsafe(32)
        self.nonce = os.environ.get("FIXAI_IPC_NONCE") or secrets.token_hex(16)
        self.seq_counter = SequenceCounter()

        self.db_manager = DatabaseManager(self.db_path)
        self.db_manager.initialize()
        self.mock_mode = mock_mode
        self.resume_thread_id = resume_thread_id
        self._pending_resume_thread_id: Optional[str] = None
        self.reboot_dry_run = mock_mode if reboot_dry_run is None else reboot_dry_run
        self.runtime_deps = runtime_deps or RuntimeDependencies(mock_mode=mock_mode)
        self.conversation_handler = ConversationHandler(
            llm=self.runtime_deps.llm,
            db_manager=self.db_manager,
            mock_mode=self.mock_mode or self.runtime_deps.mock_mode,
        )

        self._checkpointer_cm: Any = None
        self._checkpointer: Any = None
        self.compiled_graph: Any = None
        self.runner: Optional[GraphRunner] = None
        self.active_thread_id: Optional[str] = None
        self._graph_task: Optional[asyncio.Task] = None
        self._server: Optional[Server] = None
        self._connections: Set[ServerConnection] = set()
        self._send_lock = asyncio.Lock()

        self.llama_manager = LlamaManager()
        self.offline_manifest_manager = OfflineManifestManager()
        self.models_dev_manager = ModelsDevManager()
        self.external_llm_manager = ExternalLLMManager()
        self._manifest_prefetch_task: Optional[asyncio.Task] = None
        self._shutdown_event = asyncio.Event()
        self._intake_thread_id: Optional[str] = None
        self._current_hyp_index: int = -1
        self._current_hyp_text: str = ""
        self._current_sol_index: int = -1
        self._current_sol_text: str = ""
        self._current_script: str = ""
        self._evidence_emitted_count: int = 0
        self._pending_ws_keys: list[str] = []
        if self.runtime_deps.ui_notice_fn is None:
            self.runtime_deps.ui_notice_fn = self._on_ui_notice
        setup_agent_logger(
            (Path(self.runtime_deps.session_base_dir) / "logs")
            if self.runtime_deps.session_base_dir is not None
            else None
        )

    async def _on_ui_notice(self, message: str) -> None:
        log_agent_event("WARNING", message)
        await self._send_envelope(
            SERVER_EVENT_CHAT_REPLY,
            {
                "text": message,
                "proposed_delta": ConversationDelta().model_dump(),
                "proposed_changes_summary": [],
            },
        )

    # ------------------------------------------------------------------
    # Lifecycle & Handshake
    # ------------------------------------------------------------------

    def _write_ipc_secret(self, port: int) -> None:
        self.ipc_secret_path.parent.mkdir(parents=True, exist_ok=True)
        if self.ipc_secret_path.exists():
            try:
                self.ipc_secret_path.unlink()
            except OSError:
                pass
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "nonce": self.nonce,
                "port": port,
                "token": self.token,
            }
        )
        tmp_path = self.ipc_secret_path.with_suffix(".tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        _restrict_secret_acl(tmp_path)
        os.replace(tmp_path, self.ipc_secret_path)
        _restrict_secret_acl(self.ipc_secret_path)

    async def start(self) -> int:
        """Initialize AsyncSqliteSaver, bind ws://127.0.0.1:<port>, and write .ipc_secret."""
        if self.ipc_secret_path.exists():
            try:
                self.ipc_secret_path.unlink()
            except OSError:
                pass

        self._checkpointer_cm = open_checkpointer(self.db_path)
        self._checkpointer = await self._checkpointer_cm.__aenter__()
        self.compiled_graph = build_troubleshooter_graph(checkpointer=self._checkpointer)
        self.runner = GraphRunner(
            self.compiled_graph,
            db_manager=self.db_manager,
            on_event=self._on_runner_event,
        )

        if not is_loopback_host(self.host) and os.environ.get("FIXAI_ALLOW_NON_LOOPBACK") != "1":
            raise ValueError(
                f"Refusing to bind FixAI WebSocket server to non-loopback host '{self.host}'. "
                "Set FIXAI_ALLOW_NON_LOOPBACK=1 to override."
            )
        self._server = await serve(
            self._handle_connection,
            host=self.host,
            port=self.requested_port,
            process_request=self._authenticate_upgrade,
        )
        sockets = self._server.sockets
        if not sockets:
            raise RuntimeError("WebSocket server failed to bind any socket.")
        self.bound_port = int(sockets[0].getsockname()[1])
        self._write_ipc_secret(self.bound_port)

        if self.resume_thread_id:
            unregister_reboot_task(dry_run=self.reboot_dry_run)
            lock = self.db_manager.check_crash_lock(resume_thread_id=self.resume_thread_id)
            if not lock.locked:
                self.active_thread_id = self.resume_thread_id
                await prepare_post_reboot_resume(
                    self.compiled_graph,
                    self.resume_thread_id,
                    session_base_dir=self.runtime_deps.session_base_dir,
                )
                self._pending_resume_thread_id = self.resume_thread_id

        if not self.mock_mode:
            try:
                await self.models_dev_manager.start_background_refresh()
            except Exception:
                pass
            try:
                self._manifest_prefetch_task = asyncio.create_task(
                    self.offline_manifest_manager.afetch_and_verify()
                )
            except Exception:
                pass
            try:
                await self.aconfigure_llm_from_db()
            except Exception:
                pass

        return self.bound_port

    async def stop(self) -> None:
        """Gracefully cancel background tasks, flush SQLite WAL, and shut down server."""
        self.models_dev_manager.stop_background_refresh()
        if self._manifest_prefetch_task is not None and not self._manifest_prefetch_task.done():
            self._manifest_prefetch_task.cancel()
            try:
                await self._manifest_prefetch_task
            except (asyncio.CancelledError, Exception):
                pass
        self._manifest_prefetch_task = None
        self.llama_manager.stop()

        if self._graph_task is not None and not self._graph_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._graph_task), timeout=0.5)
            except asyncio.TimeoutError:
                self._graph_task.cancel()
                try:
                    await self._graph_task
                except asyncio.CancelledError:
                    pass
            except Exception:
                pass

        for conn in list(self._connections):
            try:
                await conn.close()
            except Exception:
                pass

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        if self._checkpointer_cm is not None:
            await self._checkpointer_cm.__aexit__(None, None, None)
            self._checkpointer_cm = None

        try:
            await asyncio.to_thread(self.db_manager.wal_checkpoint, "FULL")
        except Exception:
            pass

        if self.ipc_secret_path.exists():
            try:
                self.ipc_secret_path.unlink()
            except OSError:
                pass

    def _authenticate_upgrade(
        self, connection: ServerConnection, request: Request
    ) -> Optional[Response]:
        """Validate Origin allowlist and `Authorization: Bearer <token>` on WebSocket HTTP Upgrade."""
        origin = (request.headers.get("Origin") or "").strip().lower()
        allowed_prefixes = (
            "file://",
            "app://",
            "http://127.0.0.1",
            "https://127.0.0.1",
            "http://localhost",
            "https://localhost",
            "http://[::1]",
            "https://[::1]",
        )
        if origin and origin != "null" and not origin.startswith(allowed_prefixes):
            return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden Origin\n")
        auth_header = request.headers.get("Authorization", "")
        expected = f"Bearer {self.token}"
        if not auth_header or not hmac.compare_digest(auth_header.strip(), expected):
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
        return None

    # ------------------------------------------------------------------
    # Envelope Broadcast & Connection Loop
    # ------------------------------------------------------------------

    async def _send_envelope(
        self,
        event_type: str,
        payload: Dict[str, Any],
        *,
        request_id: Optional[str] = None,
        target: Optional[ServerConnection] = None,
    ) -> WSEnvelope:
        async with self._send_lock:
            env = WSEnvelope(
                type=event_type,
                seq=self.seq_counter.next(),
                request_id=request_id,
                payload=payload,
            )
            raw = env.model_dump_json()
            targets = [target] if target is not None else list(self._connections)
            stale: list[ServerConnection] = []
            for conn in targets:
                try:
                    await conn.send(raw)
                except Exception:
                    stale.append(conn)
            for conn in stale:
                self._connections.discard(conn)
            return env

    async def _handle_connection(self, connection: ServerConnection) -> None:
        self._connections.add(connection)
        if self._pending_resume_thread_id is not None:
            tid = self._pending_resume_thread_id
            self._pending_resume_thread_id = None
            self._spawn_graph_task(None, tid)
        else:
            crash_lock = self.db_manager.check_crash_lock(resume_thread_id=self.resume_thread_id)
            if crash_lock.locked and crash_lock.orphaned_session is not None:
                orphaned = crash_lock.orphaned_session
                await self._send_envelope(
                    SERVER_EVENT_AGENT_QUESTION,
                    {
                        "id": f"crash_lock:{orphaned['thread_id']}",
                        "text": (
                            f"An incomplete active session was found ('{orphaned.get('title') or orphaned['thread_id']}'). "
                            "Resume or roll back/archive it before starting a new session."
                        ),
                        "buttons": ["Resume Session", "Roll Back / Archive"],
                    },
                    target=connection,
                )
        try:
            async for raw_message in connection:
                try:
                    data = json.loads(raw_message)
                    envelope = WSEnvelope(**data)
                except Exception as exc:
                    await self._send_envelope(
                        SERVER_EVENT_ERROR,
                        {"message": f"Invalid WSEnvelope: {exc}"},
                        target=connection,
                    )
                    continue

                await self._dispatch_client_event(envelope, connection)
        finally:
            self._connections.discard(connection)

    # ------------------------------------------------------------------
    # GraphRunner Event Adapter -> Server Events
    # ------------------------------------------------------------------

    async def _on_runner_event(self, event_type: str, payload: Dict[str, Any]) -> None:
        if event_type == "node_start":
            node = str(payload.get("node", ""))
            step_key = str(payload.get("step_key") or node)
            display = str(payload.get("display_name") or NODE_DISPLAY_NAMES.get(node, node))
            if node == "web_search" and ":" in step_key:
                self._pending_ws_keys.append(step_key)
            await self._send_envelope(
                SERVER_EVENT_NODE_START,
                {"node": node, "step_key": step_key, "display_name": display},
            )
            if node in ("script_runner", "run_evidence_code", "verification_runner", "auto_rollback"):
                await self._send_envelope(
                    SERVER_EVENT_STATUS_CHANGE, {"status": "running_script"}
                )
            return

        if event_type == "node_complete":
            node = str(payload.get("node", ""))
            update = payload.get("update") or {}
            display = NODE_DISPLAY_NAMES.get(node, node)
            step_key = node
            details_parts: list[str] = []

            if node == "intake" and update.get("user_facts"):
                details_parts.extend(str(f) for f in update["user_facts"])
            elif node == "Evidence_SubGraph":
                evs = update.get("collected_evidence") or []
                if evs:
                    first_ev = evs[0]
                    ev_d = first_ev.model_dump() if hasattr(first_ev, "model_dump") else dict(first_ev)
                    step_key = f"Evidence_SubGraph:{ev_d.get('parallel_chain_id', self._evidence_emitted_count)}"
                    display = f"Evidence: {str(ev_d.get('task', ''))[:42]}"
                    details_parts.append(str(ev_d.get("result_summary") or ev_d.get("stdout_or_stderr") or ""))
            elif node == "web_search":
                ws_results = update.get("web_search_results") or []
                if ws_results:
                    for ws in ws_results:
                        ws_d = ws.model_dump() if hasattr(ws, "model_dump") else dict(ws)
                        step_key = f"web_search:{ws_d.get('parallel_search_id', self._evidence_emitted_count)}"
                        if step_key in self._pending_ws_keys:
                            self._pending_ws_keys.remove(step_key)
                        details_parts.append(f"{ws_d.get('query', '')}")
                elif self._pending_ws_keys:
                    step_key = self._pending_ws_keys.pop(0)
            elif node == "security_auditor":
                details_parts.append(
                    f"Verdict: {update.get('security_verdict')} | Tier: {update.get('rollback_tier', 'surgical')}"
                )
                if update.get("security_feedback"):
                    details_parts.append(str(update["security_feedback"]))
            elif node in ("code_output", "verification_output", "auto_rollback"):
                out_obj = (
                    update.get("rollback_output")
                    if node == "auto_rollback"
                    else update.get("execution_output") or update.get("verification_output")
                )
                if isinstance(out_obj, dict):
                    details_parts.append(
                        "\n".join(
                            p
                            for p in (
                                f"Exit: {out_obj.get('exit_code')}",
                                str(out_obj.get("stdout") or ""),
                                str(out_obj.get("stderr") or ""),
                            )
                            if p
                        )
                    )

            summary_text = str(
                update.get("current_hypothesis")
                or ("Generated remediation plan" if update.get("current_solution") else None)
                or update.get("security_verdict")
                or f"Completed {display}"
            )[:240]
            details_text = "\n".join(p for p in details_parts if p).strip() or summary_text
            log_agent_event("INFO", f"Node completed: {node} ({summary_text})")

            await self._send_envelope(
                SERVER_EVENT_NODE_COMPLETE,
                {
                    "node": node,
                    "step_key": step_key,
                    "display_name": display,
                    "result_summary": summary_text,
                    "details": details_text,
                    "expandable": node in (
                        "intake",
                        "Evidence_SubGraph",
                        "web_search",
                        "code_output",
                        "security_auditor",
                        "verification_output",
                        "auto_rollback",
                    ),
                },
            )

            if node in ("script_runner", "run_evidence_code", "verification_runner", "auto_rollback"):
                await self._send_envelope(
                    SERVER_EVENT_STATUS_CHANGE, {"status": "working"}
                )

            if node == "intake":
                for fact in update.get("user_facts") or []:
                    idx = self._evidence_emitted_count
                    self._evidence_emitted_count += 1
                    await self._send_envelope(
                        SERVER_EVENT_EVIDENCE_UPDATE,
                        {
                            "index": idx,
                            "category": "user_fact",
                            "task": "System Fact",
                            "result_summary": str(fact),
                            "code": "",
                            "raw_output": str(fact),
                        },
                    )
            elif node == "Evidence_SubGraph":
                for ev in update.get("collected_evidence") or []:
                    ev_dict = ev.model_dump() if hasattr(ev, "model_dump") else dict(ev)
                    idx = self._evidence_emitted_count
                    self._evidence_emitted_count += 1
                    await self._send_envelope(
                        SERVER_EVENT_EVIDENCE_UPDATE,
                        {
                            "index": idx,
                            "category": "evidence",
                            "task": ev_dict.get("task", ""),
                            "result_summary": ev_dict.get("result_summary", ""),
                            "code": ev_dict.get("code", ""),
                            "raw_output": ev_dict.get("stdout_or_stderr", ""),
                        },
                    )
            elif node == "web_search":
                for ws_item in update.get("web_search_results") or []:
                    ws_dict = ws_item.model_dump() if hasattr(ws_item, "model_dump") else dict(ws_item)
                    idx = self._evidence_emitted_count
                    self._evidence_emitted_count += 1
                    await self._send_envelope(
                        SERVER_EVENT_EVIDENCE_UPDATE,
                        {
                            "index": idx,
                            "category": "web_search",
                            "task": ws_dict.get("query", ""),
                            "result_summary": str(ws_dict.get("result") or "")[:300],
                            "code": ws_dict.get("query", ""),
                            "raw_output": str(ws_dict.get("result") or ""),
                        },
                    )
            elif node == "hypothesis_generation":
                if update.get("current_hypothesis"):
                    self._current_hyp_index += 1
                    self._current_hyp_text = str(update.get("current_hypothesis", ""))
                    self._current_sol_index = -1
                    self._current_sol_text = ""
                    self._current_script = ""
                    await self._send_envelope(
                        SERVER_EVENT_HYPOTHESIS_UPDATE,
                        {
                            "index": self._current_hyp_index,
                            "text": self._current_hyp_text,
                            "status": "under_process",
                            "solutions": [],
                        },
                    )
            elif node == "solution_generation" and update.get("current_solution"):
                self._current_sol_index += 1
                self._current_sol_text = str(update.get("current_solution", ""))
                self._current_script = ""
                await self._send_envelope(
                    SERVER_EVENT_SOLUTION_UPDATE,
                    {
                        "hyp_index": self._current_hyp_index,
                        "sol_index": max(0, self._current_sol_index),
                        "text": self._current_sol_text,
                        "status": "under_process",
                        "script": "",
                        "output": "",
                    },
                )
            elif node == "script_generation" and update.get("ps_code"):
                self._current_script = str(update.get("ps_code", ""))
                await self._send_envelope(
                    SERVER_EVENT_SOLUTION_UPDATE,
                    {
                        "hyp_index": self._current_hyp_index,
                        "sol_index": max(0, self._current_sol_index),
                        "text": self._current_sol_text,
                        "status": "under_process",
                        "script": self._current_script,
                        "output": "",
                    },
                )
            elif node == "security_auditor" and update.get("security_verdict") == "rejected":
                await self._send_envelope(
                    SERVER_EVENT_SOLUTION_UPDATE,
                    {
                        "hyp_index": self._current_hyp_index,
                        "sol_index": max(0, self._current_sol_index),
                        "text": self._current_sol_text,
                        "status": "rejected",
                        "script": self._current_script,
                        "output": str(update.get("security_feedback") or "Rejected by security audit"),
                    },
                )
            elif node == "script_runner" and isinstance(update.get("execution_output"), dict):
                exec_out = update["execution_output"]
                combined_out = "\n".join(
                    p for p in (exec_out.get("stdout", ""), exec_out.get("stderr", "")) if p
                )
                succeeded = int(exec_out.get("exit_code", 99)) == 0 and not bool(exec_out.get("fatal", False))
                await self._send_envelope(
                    SERVER_EVENT_SOLUTION_UPDATE,
                    {
                        "hyp_index": self._current_hyp_index,
                        "sol_index": max(0, self._current_sol_index),
                        "text": self._current_sol_text,
                        "status": "succeeded" if succeeded else "failed",
                        "script": self._current_script,
                        "output": combined_out,
                    },
                )
            elif node == "code_output" and update.get("script_retries"):
                await self._send_envelope(
                    SERVER_EVENT_SOLUTION_UPDATE,
                    {
                        "hyp_index": self._current_hyp_index,
                        "sol_index": max(0, self._current_sol_index),
                        "text": self._current_sol_text,
                        "status": "failed",
                        "script": self._current_script,
                        "output": "\n".join(update.get("solution_combined_feedbacks") or []),
                    },
                )
            elif node == "auto_rollback":
                rb_out = update.get("rollback_output") or {}
                rb_text = "\n".join(
                    p for p in (rb_out.get("stdout", ""), rb_out.get("stderr", "")) if p
                )
                await self._send_envelope(
                    SERVER_EVENT_SOLUTION_UPDATE,
                    {
                        "hyp_index": self._current_hyp_index,
                        "sol_index": max(0, self._current_sol_index),
                        "text": self._current_sol_text,
                        "status": "failed",
                        "script": self._current_script,
                        "output": rb_text or "Automatic rollback executed.",
                    },
                )
                await self._send_envelope(
                    SERVER_EVENT_HYPOTHESIS_UPDATE,
                    {
                        "index": self._current_hyp_index,
                        "text": self._current_hyp_text,
                        "status": "failed",
                        "solutions": [],
                    },
                )
            elif node == "verification_human_approval":
                if update.get("approved_by_user") is True:
                    await self._send_envelope(
                        SERVER_EVENT_SOLUTION_UPDATE,
                        {
                            "hyp_index": max(0, self._current_hyp_index),
                            "sol_index": max(0, self._current_sol_index),
                            "text": self._current_sol_text,
                            "status": "succeeded",
                            "script": self._current_script,
                            "output": "",
                        },
                    )
                    await self._send_envelope(
                        SERVER_EVENT_HYPOTHESIS_UPDATE,
                        {
                            "index": self._current_hyp_index,
                            "text": self._current_hyp_text,
                            "status": "succeeded",
                            "solutions": [],
                        },
                    )
                elif update.get("approved_by_user") is False:
                    await self._send_envelope(
                        SERVER_EVENT_HYPOTHESIS_UPDATE,
                        {
                            "index": self._current_hyp_index,
                            "text": self._current_hyp_text,
                            "status": "rejected",
                            "solutions": [],
                        },
                    )

        elif event_type == "paused":
            await self._send_envelope(
                SERVER_EVENT_PAUSED,
                {
                    "node": payload.get("node"),
                    "reason": payload.get("reason", "user_stop_requested"),
                    "disable_resume": bool(payload.get("disable_resume", False)),
                },
            )
            await self._send_envelope(
                SERVER_EVENT_STATUS_CHANGE, {"status": "waiting_for_user"}
            )

    def _spawn_graph_task(
        self,
        initial_input: Optional[Dict[str, Any]],
        thread_id: str,
    ) -> None:
        async def _run() -> None:
            assert self.runner is not None
            await self._send_envelope(SERVER_EVENT_STATUS_CHANGE, {"status": "working"})
            try:
                outcome: RunnerOutcome = await self.runner.run(
                    initial_input,
                    thread_id=thread_id,
                    runtime_deps=self.runtime_deps,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._send_envelope(
                    SERVER_EVENT_ERROR, {"message": f"Diagnostic execution failed: {exc}"}
                )
                await asyncio.to_thread(self.db_manager.update_session_status, thread_id, "paused")
                return

            if outcome.status == "reboot_requested":
                exec_out = (outcome.final_state or {}).get("execution_output") or {}
                next_phase = int(exec_out.get("phase_index", 1)) + 1
                handshake = await asyncio.to_thread(
                    initiate_reboot_handshake,
                    thread_id,
                    next_phase,
                    self.db_manager,
                    session_base_dir=self.runtime_deps.session_base_dir,
                    app_executable=resolve_app_executable(),
                    dry_run=self.reboot_dry_run,
                )
                await self._send_envelope(
                    SERVER_EVENT_REBOOT_REQUIRED,
                    {
                        "thread_id": thread_id,
                        "next_phase": next_phase,
                        "task_name": handshake["task_name"],
                        "agent_reboot_initiated": True,
                    },
                )
                return

            if outcome.status == "paused":
                if outcome.paused_node == "rollback_infeasible_approval":
                    await self._send_envelope(
                        SERVER_EVENT_AGENT_QUESTION,
                        {
                            "id": "rollback_infeasible",
                            "text": "Automatic rollback is infeasible for this action. Proceed anyway?",
                            "buttons": ["Yes", "No"],
                        },
                    )
                elif outcome.paused_node == "hypothesis_limit_hit":
                    await self._send_envelope(
                        SERVER_EVENT_AGENT_QUESTION,
                        {
                            "id": "hypothesis_limit_hit",
                            "text": (
                                "Maximum hypothesis attempts reached. Would you like to allow 2 more tries "
                                "or stop the diagnostic session?"
                            ),
                            "buttons": ["Allow 2 More Tries", "Stop Session"],
                        },
                    )
                elif outcome.paused_node == "verification_human_approval":
                    await self._send_envelope(
                        SERVER_EVENT_AGENT_QUESTION,
                        {
                            "id": "verification_confirm",
                            "text": "Is your problem solved?",
                            "buttons": ["Solved", "Still broken"],
                        },
                    )
                return

            if outcome.status == "completed":
                final = outcome.final_state or {}
                rb_out = final.get("rollback_output") or {}
                if rb_out.get("succeeded"):
                    await asyncio.to_thread(self.db_manager.update_session_status, thread_id, "archived")
                    await self._send_envelope(
                        SERVER_EVENT_SESSION_END,
                        {"summary": "Automatic rollback restored system state.", "success": False},
                    )
                elif final.get("paused_node") == "rollback_failed_report":
                    await asyncio.to_thread(self.db_manager.update_session_status, thread_id, "paused")
                    steps = (final.get("feedback_by_user") or "").splitlines()
                    await self._send_envelope(
                        SERVER_EVENT_SESSION_END,
                        {
                            "summary": "Rollback failed; manual recovery required.",
                            "success": False,
                            "recovery_steps": steps,
                        },
                    )
                elif final.get("problem_resolved") and final.get("approved_by_user") is True:
                    await asyncio.to_thread(self.db_manager.update_session_status, thread_id, "completed")
                    await self._send_envelope(
                        SERVER_EVENT_SESSION_END,
                        {"summary": "Problem resolved and verified.", "success": True},
                    )
                elif final.get("paused_node") == "verification_human_approval":
                    await asyncio.to_thread(self.db_manager.update_session_status, thread_id, "paused")
                    await self._send_envelope(
                        SERVER_EVENT_AGENT_QUESTION,
                        {
                            "id": "verification_confirm",
                            "text": "Is your problem solved?",
                            "buttons": ["Solved", "Still broken"],
                        },
                    )
                    await self._send_envelope(
                        SERVER_EVENT_STATUS_CHANGE, {"status": "waiting_for_user"}
                    )
                elif final.get("proceed_without_rollback_approved") is False:
                    await asyncio.to_thread(self.db_manager.update_session_status, thread_id, "paused")
                    await self._send_envelope(
                        SERVER_EVENT_SESSION_END,
                        {
                            "summary": (
                                "Stopped: No rollback-capable solution was available or approved for this issue."
                            ),
                            "success": False,
                        },
                    )
                else:
                    await asyncio.to_thread(self.db_manager.update_session_status, thread_id, "completed")
                    await self._send_envelope(
                        SERVER_EVENT_SESSION_END,
                        {
                            "summary": "Diagnostic workflow finished.",
                            "success": bool(final.get("problem_resolved")),
                        },
                    )

        self._graph_task = asyncio.create_task(_run())

    # ------------------------------------------------------------------
    # Client -> Server Dispatch
    # ------------------------------------------------------------------

    async def _dispatch_client_event(
        self, envelope: WSEnvelope, connection: ServerConnection
    ) -> None:
        ev = envelope.type
        req_id = envelope.request_id
        payload = envelope.payload

        try:
            if ev == "intake_chat":
                parsed = IntakeChatPayload(**payload)
                if parsed.new_session:
                    self._intake_thread_id = None
                crash_lock = self.db_manager.check_crash_lock()
                if crash_lock.locked and crash_lock.orphaned_session is not None:
                    await self._send_envelope(
                        SERVER_EVENT_ERROR,
                        {
                            "code": "CRASH_LOCK_ACTIVE",
                            "message": "An incomplete active session exists.",
                            "orphaned_thread_id": crash_lock.orphaned_session["thread_id"],
                        },
                        request_id=req_id,
                        target=connection,
                    )
                    return

                if not self._intake_thread_id or self.db_manager.get_session(self._intake_thread_id) is None:
                    tid = f"sess-{uuid.uuid4().hex[:12]}"
                    self._intake_thread_id = tid
                    self.db_manager.create_session(
                        thread_id=tid,
                        title=parsed.text[:80],
                        engine_used="mock" if self.mock_mode else (self.db_manager.get_config("execution_mode") or "cloud"),
                        provider_or_model=self.db_manager.get_config("selected_model") or "mock-model",
                        problem_summary=parsed.text,
                        status="paused",
                    )
                tid = self._intake_thread_id
                await self._send_envelope(SERVER_EVENT_STATUS_CHANGE, {"status": "generating"})
                turn = await self.conversation_handler.handle_intake_message(tid, parsed.text)
                if turn.problem_defined and turn.refined_problem:
                    self.db_manager.update_session_status(
                        tid,
                        "paused",
                        problem_summary=turn.refined_problem,
                        title=turn.refined_problem[:80],
                    )
                await self._send_envelope(
                    SERVER_EVENT_CHAT_REPLY,
                    {
                        "text": turn.reply_text,
                        "proposed_delta": ConversationDelta().model_dump(),
                        "proposed_changes_summary": [],
                        "intake_mode": True,
                        "problem_defined": turn.problem_defined,
                        "refined_problem": turn.refined_problem or "",
                        "thread_id": tid,
                    },
                    request_id=req_id,
                )
                if turn.problem_defined:
                    await self._send_envelope(
                        SERVER_EVENT_AGENT_QUESTION,
                        {
                            "id": "start_troubleshooting",
                            "text": turn.reply_text,
                            "buttons": ["Start Troubleshooting"],
                            "refined_problem": turn.refined_problem or parsed.text,
                            "thread_id": tid,
                            "keep_text_silent": True,
                        },
                    )
                await self._send_envelope(SERVER_EVENT_STATUS_CHANGE, {"status": "idle"})

            elif ev == "start":
                parsed = StartPayload(**payload)
                crash_lock = self.db_manager.check_crash_lock()
                if crash_lock.locked and crash_lock.orphaned_session is not None:
                    await self._send_envelope(
                        SERVER_EVENT_ERROR,
                        {
                            "code": "CRASH_LOCK_ACTIVE",
                            "message": "An incomplete active session exists.",
                            "orphaned_thread_id": crash_lock.orphaned_session["thread_id"],
                        },
                        request_id=req_id,
                        target=connection,
                    )
                    return

                promoted_tid = (
                    parsed.thread_id
                    if parsed.thread_id and self.db_manager.get_session(parsed.thread_id) is not None
                    else None
                )
                thread_id = promoted_tid or f"sess-{uuid.uuid4().hex[:12]}"
                self.active_thread_id = thread_id
                self._intake_thread_id = None
                self._current_hyp_index = -1
                self._current_sol_index = -1
                self._current_sol_text = ""
                self._current_script = ""
                self._evidence_emitted_count = 0
                self._pending_ws_keys = []
                if promoted_tid:
                    self.db_manager.update_session_status(
                        thread_id,
                        "active",
                        problem_summary=parsed.problem,
                        title=parsed.problem[:80],
                    )
                else:
                    self.db_manager.create_session(
                        thread_id=thread_id,
                        title=parsed.problem[:80],
                        engine_used="mock" if self.mock_mode else (self.db_manager.get_config("execution_mode") or "cloud"),
                        provider_or_model=self.db_manager.get_config("selected_model") or "mock-model",
                        problem_summary=parsed.problem,
                        status="active",
                    )
                assert self.runner is not None
                self.runner.clear_stop()
                web_enabled = self.db_manager.get_config("web_search_enabled", "false") == "true"
                initial = TroubleshooterState(
                    thread_id=thread_id,
                    user_message=parsed.problem,
                    exact_problem=parsed.problem,
                    web_search_enabled=web_enabled,
                ).model_dump()
                self._spawn_graph_task(initial, thread_id)

            elif ev == "stop":
                if self.runner is not None and self.runner.is_running:
                    self.runner.request_stop()
                else:
                    await self._send_envelope(
                        SERVER_EVENT_PAUSED,
                        {"node": self.runner.paused_node if self.runner else None, "reason": "idle"},
                        request_id=req_id,
                    )

            elif ev == "user_message":
                parsed = UserMessagePayload(**payload)
                if not self.active_thread_id:
                    await self._send_envelope(
                        SERVER_EVENT_ERROR,
                        {"message": "No active troubleshooting session."},
                        request_id=req_id,
                        target=connection,
                    )
                    return

                await self._send_envelope(SERVER_EVENT_STATUS_CHANGE, {"status": "generating"})
                snapshot = await self.compiled_graph.aget_state(
                    {"configurable": {"thread_id": self.active_thread_id}}
                )
                state_values = dict(snapshot.values) if snapshot and snapshot.values else {}
                turn = await self.conversation_handler.handle_message(
                    self.active_thread_id, parsed.text, state_values
                )
                await self._send_envelope(
                    SERVER_EVENT_CHAT_REPLY,
                    {
                        "text": turn.reply_text,
                        "proposed_delta": turn.proposed_delta.model_dump(),
                        "proposed_changes_summary": turn.proposed_changes_summary,
                    },
                    request_id=req_id,
                )
                for q_idx, queued_sol in enumerate(turn.proposed_delta.suggested_solutions):
                    await self._send_envelope(
                        SERVER_EVENT_SOLUTION_UPDATE,
                        {
                            "hyp_index": max(0, self._current_hyp_index),
                            "sol_index": max(0, self._current_sol_index + 1 + q_idx),
                            "text": queued_sol,
                            "status": "queued",
                            "script": "",
                            "output": "",
                        },
                    )
                await self._send_envelope(
                    SERVER_EVENT_STATUS_CHANGE, {"status": "waiting_for_user"}
                )

            elif ev == "yes_reply":
                parsed = YesReplyPayload(**payload)
                if parsed.question_id == "offline_fallback_failed":
                    launch_res = await self._start_offline_llama_from_db(
                        preferred_backend_override="cpu"
                    )
                    if launch_res.ok:
                        await self.aconfigure_llm_from_db()
                        await self._send_envelope(
                            SERVER_EVENT_CHAT_REPLY,
                            {
                                "text": f"Built-in offline AI restarted in CPU fallback mode on port {launch_res.port}.",
                                "proposed_delta": ConversationDelta().model_dump(),
                                "proposed_changes_summary": [],
                            },
                            request_id=req_id,
                            target=connection,
                        )
                        await self._send_envelope(
                            SERVER_EVENT_STATUS_CHANGE,
                            {"status": "idle"},
                            target=connection,
                        )
                    else:
                        await self._send_envelope(
                            SERVER_EVENT_ERROR,
                            {"message": launch_res.error or "CPU retry failed."},
                            request_id=req_id,
                            target=connection,
                        )
                    return
                if parsed.question_id.startswith("crash_lock:"):
                    tid = parsed.question_id.split(":", 1)[1]
                    await self._reconcile_orphaned_session(tid, "resume", request_id=req_id, connection=connection)
                    return
                if not self.active_thread_id:
                    return
                if self._graph_task is not None and not self._graph_task.done():
                    await self._graph_task
                turn = await self.conversation_handler.handle_yes_reply(
                    self.active_thread_id, parsed.question_id
                )
                assert self.runner is not None
                as_node = self._resolve_resume_as_node(parsed.question_id)
                await self.runner.apply_conversation_delta(
                    self.active_thread_id, turn.proposed_delta, as_node=as_node
                )
                self.runner.clear_stop()
                self.db_manager.update_session_status(self.active_thread_id, "active")
                await self._send_envelope(SERVER_EVENT_RESUMED, {}, request_id=req_id)
                self._spawn_graph_task(None, self.active_thread_id)

            elif ev == "no_reply":
                parsed = NoReplyPayload(**payload)
                if parsed.question_id.startswith("crash_lock:"):
                    tid = parsed.question_id.split(":", 1)[1]
                    await self._reconcile_orphaned_session(tid, "rollback", request_id=req_id, connection=connection)
                    return
                if not self.active_thread_id or self.runner is None:
                    return
                if self._graph_task is not None and not self._graph_task.done():
                    await self._graph_task
                if parsed.question_id == "hypothesis_limit_hit":
                    self.db_manager.update_session_status(self.active_thread_id, "archived")
                    await self._send_envelope(
                        SERVER_EVENT_SESSION_END,
                        {"summary": "Session stopped after reaching hypothesis limit.", "success": False},
                        request_id=req_id,
                    )
                    return
                turn = await self.conversation_handler.handle_no_reply(
                    self.active_thread_id, parsed.question_id, parsed.reason
                )
                as_node = self._resolve_resume_as_node(parsed.question_id)
                await self.runner.apply_conversation_delta(
                    self.active_thread_id, turn.proposed_delta, as_node=as_node
                )
                self.runner.clear_stop()
                self.db_manager.update_session_status(self.active_thread_id, "active")
                await self._send_envelope(SERVER_EVENT_RESUMED, {}, request_id=req_id)
                self._spawn_graph_task(None, self.active_thread_id)

            elif ev == "resume_with_changes":
                if not self.active_thread_id or self.runner is None:
                    return
                if self._graph_task is not None and not self._graph_task.done():
                    await self._graph_task
                delta = self.conversation_handler.get_uncommitted_delta(self.active_thread_id)
                as_node = self._resolve_resume_as_node()
                if delta is not None:
                    await self.runner.apply_conversation_delta(
                        self.active_thread_id, delta, as_node=as_node
                    )
                self.runner.clear_stop()
                self.db_manager.update_session_status(self.active_thread_id, "active")
                await self._send_envelope(SERVER_EVENT_RESUMED, {}, request_id=req_id)
                self._spawn_graph_task(None, self.active_thread_id)

            elif ev == "resume_without_changes":
                if not self.active_thread_id or self.runner is None:
                    return
                if self._graph_task is not None and not self._graph_task.done():
                    await self._graph_task
                self.db_manager.clear_conversation_delta(self.active_thread_id)
                self.runner.clear_stop()
                self.db_manager.update_session_status(self.active_thread_id, "active")
                await self._send_envelope(SERVER_EVENT_RESUMED, {}, request_id=req_id)
                self._spawn_graph_task(None, self.active_thread_id)

            elif ev == "problem_solved":
                if not self.active_thread_id or self.runner is None:
                    return
                if self._graph_task is not None and not self._graph_task.done():
                    await self._graph_task
                self.conversation_handler.record_turn(self.active_thread_id, "user", "Solved")
                await self.runner.apply_conversation_delta(
                    self.active_thread_id,
                    ConversationDelta(decision="approved"),
                    as_node="verification_output",
                )
                self.runner.clear_stop()
                self._spawn_graph_task(None, self.active_thread_id)

            elif ev == "problem_not_solved":
                if not self.active_thread_id or self.runner is None:
                    return
                if self._graph_task is not None and not self._graph_task.done():
                    await self._graph_task
                reason = str(payload.get("reason", "User reported issue still broken"))
                self.conversation_handler.record_turn(
                    self.active_thread_id, "user", f"Still broken ({reason})"
                )
                await self.runner.apply_conversation_delta(
                    self.active_thread_id,
                    ConversationDelta(decision="rejected", decision_reason=reason),
                    as_node="verification_output",
                )
                self.runner.clear_stop()
                self._spawn_graph_task(None, self.active_thread_id)

            elif ev == "hardware_query":
                hw = await asyncio.to_thread(detect_hardware)
                if hw.warnings:
                    log_agent_event("WARNING", f"Hardware detection warnings: {'; '.join(hw.warnings)}")
                prefetch_task = self._manifest_prefetch_task
                if prefetch_task is not None:
                    try:
                        manifest_res = await prefetch_task
                    except Exception:
                        manifest_res = await self.offline_manifest_manager.afetch_and_verify()
                    finally:
                        if self._manifest_prefetch_task is prefetch_task:
                            self._manifest_prefetch_task = None
                else:
                    manifest_res = await self.offline_manifest_manager.afetch_and_verify()
                tier_meta = self.offline_manifest_manager.select_tier_for_hardware(
                    manifest_res.manifest, hw
                )
                hw_dict = hw.model_dump()
                hw_dict["offline_tier_details"] = tier_meta
                hw_dict["offline_manifest_verified"] = manifest_res.verified
                hw_dict["offline_manifest_source"] = manifest_res.source
                hw_dict["offline_manifest_guidance"] = manifest_res.guidance
                hw_dict["offline_models_dir"] = str(
                    self.db_manager.get_config("offline_models_dir") or get_default_models_dir()
                )
                await self._send_envelope(
                    SERVER_EVENT_HARDWARE_INFO, hw_dict, request_id=req_id, target=connection
                )

            elif ev == "detect_external_servers":
                servers = await self.external_llm_manager.adetect_running_servers()
                await self._send_envelope(
                    SERVER_EVENT_EXTERNAL_SERVERS,
                    {"servers": servers},
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "catalog_fetch":
                res = await self.models_dev_manager.aget_catalog()
                filtered_raw = filter_text_catalog(res.catalog)
                providers = self.models_dev_manager.list_providers(catalog=filtered_raw)
                filtered_catalog = {
                    p["id"]: filtered_raw[p["id"]] for p in providers if p["id"] in filtered_raw
                }
                await self._send_envelope(
                    SERVER_EVENT_CATALOG_DATA,
                    {
                        "source": res.source,
                        "providers": providers,
                        "catalog": filtered_catalog,
                    },
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "smoke_test":
                parsed = SmokeTestPayload(**payload)
                port = parsed.port
                api_key = parsed.api_key
                model_name = parsed.model
                if parsed.mode == "builtin_offline" and port is None:
                    if not self.llama_manager.is_running():
                        launch_res = await self._start_offline_llama_from_db(
                            model_path_override=self.db_manager.get_config("offline_model_path")
                        )
                        if not launch_res.ok:
                            await self._send_envelope(
                                SERVER_EVENT_SMOKE_TEST_RESULT,
                                {"ok": False, "latency_ms": 0.0, "response_preview": "", "error": launch_res.error},
                                request_id=req_id,
                                target=connection,
                            )
                            return
                    port = self.llama_manager.port
                    api_key = self.llama_manager.api_key or ""
                    model_name = model_name or (self.llama_manager.active_model_path.name if self.llama_manager.active_model_path else "active_model.gguf")
                result = await arun_smoke_test(
                    execution_mode=parsed.mode,
                    model_name=model_name,
                    provider_id=parsed.provider_id,
                    api_key=api_key,
                    base_url=parsed.base_url,
                    port=port,
                )
                tav_key = parsed.tavily_key.strip()
                if result.ok and parsed.web_search_enabled and tav_key:
                    tav_res = await arun_tavily_smoke_test(tav_key)
                    if not tav_res.ok:
                        result = SmokeTestResult(
                            ok=False,
                            latency_ms=round(result.latency_ms + tav_res.latency_ms, 2),
                            error=f"Tavily API smoke test failed: {tav_res.error}",
                        )
                await self._send_envelope(
                    SERVER_EVENT_SMOKE_TEST_RESULT,
                    result.model_dump(),
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "save_onboarding_config":
                parsed = SaveOnboardingConfigPayload(**payload)
                self.db_manager.set_config("theme", parsed.theme)
                self.db_manager.set_config("terms_accepted", "true" if parsed.terms_accepted else "false")
                if parsed.terms_accepted:
                    if not self.db_manager.get_config("terms_accepted_at"):
                        self.db_manager.set_config(
                            "terms_accepted_at",
                            datetime.now(timezone.utc).isoformat(),
                        )
                    self.db_manager.set_config("terms_version", parsed.terms_version)
                self.db_manager.set_config("execution_mode", parsed.mode)
                self.db_manager.set_config("selected_provider", parsed.provider_id)
                self.db_manager.set_config("selected_model", parsed.model)
                if parsed.base_url and parsed.base_url.strip():
                    validate_outbound_url(parsed.base_url, allow_http_loopback=True)
                self.db_manager.set_config("external_endpoint_url", parsed.base_url)
                self.db_manager.set_config(
                    "web_search_enabled", "true" if parsed.web_search_enabled else "false"
                )
                if parsed.offline_tier:
                    self.db_manager.set_config("offline_tier", parsed.offline_tier)
                if parsed.offline_model_path:
                    self.db_manager.set_config("offline_model_path", parsed.offline_model_path)
                if parsed.api_key:
                    target = parsed.provider_id if parsed.mode == "cloud" else "external_local"
                    if target:
                        write_api_key(target, parsed.api_key)
                if parsed.tavily_key:
                    write_api_key("tavily", parsed.tavily_key)

                if not self.mock_mode:
                    try:
                        await self.aconfigure_llm_from_db()
                    except Exception:
                        pass

                await self._send_envelope(
                    SERVER_EVENT_STATUS_CHANGE,
                    {"status": "idle"},
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "set_theme":
                parsed = SetThemePayload(**payload)
                if parsed.theme in ("light", "grey", "black"):
                    self.db_manager.set_config("theme", parsed.theme)
                await self._send_envelope(
                    SERVER_EVENT_SETTINGS_DATA,
                    self._build_settings_payload(),
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "get_settings":
                await self._send_envelope(
                    SERVER_EVENT_SETTINGS_DATA,
                    self._build_settings_payload(),
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "delete_api_key":
                parsed = DeleteApiKeyPayload(**payload)
                deleted = delete_api_key(parsed.provider)
                data = self._build_settings_payload()
                data["deleted_provider"] = parsed.provider
                data["deleted"] = deleted
                await self._send_envelope(
                    SERVER_EVENT_SETTINGS_DATA,
                    data,
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "save_web_search_settings":
                parsed = SaveWebSearchSettingsPayload(**payload)
                tav_key = parsed.tavily_key.strip()
                if parsed.web_search_enabled and tav_key:
                    tav_res = await arun_tavily_smoke_test(tav_key)
                    if not tav_res.ok:
                        err_payload = self._build_settings_payload()
                        err_payload["search_ok"] = False
                        err_payload["search_error"] = (
                            f"Tavily API smoke test failed: {tav_res.error}"
                        )
                        await self._send_envelope(
                            SERVER_EVENT_SETTINGS_DATA,
                            err_payload,
                            request_id=req_id,
                            target=connection,
                        )
                        return
                self.db_manager.set_config(
                    "web_search_enabled", "true" if parsed.web_search_enabled else "false"
                )
                if tav_key:
                    write_api_key("tavily", tav_key)
                ok_payload = self._build_settings_payload()
                ok_payload["search_ok"] = True
                await self._send_envelope(
                    SERVER_EVENT_SETTINGS_DATA,
                    ok_payload,
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "download_offline_assets":
                parsed = DownloadOfflineAssetsPayload(**payload)
                await self._handle_download_offline_assets(parsed, req_id, connection)

            elif ev == "upgrade_offline_model":
                parsed = UpgradeOfflineModelPayload(**payload)
                await self._handle_upgrade_offline_model(parsed, req_id, connection)

            elif ev == "check_offline_model_update":
                await self._handle_check_offline_model_update(req_id, connection)

            elif ev == "shutdown":
                self._shutdown_event.set()
                await self._send_envelope(
                    SERVER_EVENT_STATUS_CHANGE,
                    {"status": "idle"},
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "reconcile_session":
                parsed = ReconcileSessionPayload(**payload)
                await self._reconcile_orphaned_session(
                    parsed.thread_id, parsed.action, request_id=req_id, connection=connection
                )

            elif ev == "list_sessions":
                sessions = self.db_manager.list_sessions()
                await self._send_envelope(
                    SERVER_EVENT_SESSIONS_LIST,
                    {"sessions": sessions},
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "load_session":
                tid = payload.get("thread_id")
                session = self.db_manager.get_session(str(tid)) if tid else None
                if session is None:
                    await self._send_envelope(
                        SERVER_EVENT_ERROR,
                        {"message": f"Session not found: {tid}"},
                        request_id=req_id,
                        target=connection,
                    )
                    return
                self.active_thread_id = str(tid)
                await self._send_sync_state(str(tid), request_id=req_id, target=connection)

            elif ev == "delete_session":
                tid = str(payload.get("thread_id", ""))
                deleted = self.db_manager.delete_session(
                    tid,
                    session_base_dir=self.runtime_deps.session_base_dir,
                    program_data_dir=self.runtime_deps.program_data_dir,
                )
                if self.active_thread_id == tid:
                    self.active_thread_id = None
                await self._send_envelope(
                    SERVER_EVENT_SESSIONS_LIST,
                    {"deleted": deleted, "sessions": self.db_manager.list_sessions()},
                    request_id=req_id,
                    target=connection,
                )

            elif ev == "sync_session_state":
                parsed = SyncSessionStatePayload(**payload)
                await self._send_sync_state(parsed.thread_id, request_id=req_id, target=connection)

            elif ev == "close_check":
                active_node = self.runner.current_node if self.runner else None
                is_running = bool(self.runner and self.runner.is_running)
                blocking_repair = is_running and active_node in ("script_runner", "auto_rollback")
                reason = (
                    "A repair script is currently running on your system. Please wait for it to complete to ensure system stability."
                    if blocking_repair
                    else ("Waiting for the current diagnostic check to finish..." if is_running else None)
                )
                if reason:
                    await self._send_envelope(
                        SERVER_EVENT_CLOSE_WARNING,
                        {"reason": reason, "blocking_repair": blocking_repair},
                        target=connection,
                    )
                await self._send_envelope(
                    SERVER_EVENT_CLOSE_STATUS,
                    {
                        "can_close": not blocking_repair,
                        "blocking_repair": blocking_repair,
                        "is_running": is_running,
                        "active_node": active_node,
                        "reason": reason,
                    },
                    request_id=req_id,
                    target=connection,
                )

            else:
                await self._send_envelope(
                    SERVER_EVENT_ERROR,
                    {"message": f"Unsupported event type: {ev}"},
                    request_id=req_id,
                    target=connection,
                )

        except Exception as exc:
            await self._send_envelope(
                SERVER_EVENT_ERROR,
                {"message": str(exc)},
                request_id=req_id,
                target=connection,
            )

    async def _restore_tracking_counters(self, thread_id: str) -> Dict[str, Any]:
        """Restore server-side hypothesis/solution/evidence emission counters from checkpoint."""
        snapshot = await self.compiled_graph.aget_state(
            {"configurable": {"thread_id": thread_id}}
        )
        vals = dict(snapshot.values) if snapshot and snapshot.values else {}
        hyp_hist = vals.get("hypothesis_history") or []
        sol_hist = vals.get("solution_history") or []
        self._current_hyp_index = len(hyp_hist) - 1 if hyp_hist else -1
        self._current_hyp_text = str(vals.get("current_hypothesis") or "")
        if sol_hist and hyp_hist:
            last_hyp_idx = len(hyp_hist) - 1
            tagged = [
                s
                for s in sol_hist
                if isinstance(s, dict) and s.get("hypothesis_index") == last_hyp_idx
            ]
            if tagged:
                self._current_sol_index = len(tagged) - 1
            elif any(isinstance(s, dict) and "hypothesis_index" in s for s in sol_hist):
                self._current_sol_index = -1
            else:
                self._current_sol_index = len(sol_hist) - 1
        else:
            self._current_sol_index = len(sol_hist) - 1 if sol_hist else -1
        self._current_sol_text = str(vals.get("current_solution") or "")
        self._current_script = str(vals.get("ps_code") or "")
        facts = vals.get("user_facts") or []
        evs = vals.get("collected_evidence") or []
        ws_res = vals.get("web_search_results") or []
        self._evidence_emitted_count = len(facts) + len(evs) + len(ws_res)
        self._pending_ws_keys = []
        return vals

    async def _send_sync_state(
        self,
        thread_id: str,
        *,
        request_id: Optional[str],
        target: ServerConnection,
    ) -> None:
        values = await self._restore_tracking_counters(thread_id)
        delta = self.conversation_handler.get_uncommitted_delta(thread_id)
        history = self.db_manager.get_conversation_log(thread_id)
        session = self.db_manager.get_session(thread_id)
        await self._send_envelope(
            SERVER_EVENT_SESSION_STATE_SYNC,
            {
                "thread_id": thread_id,
                "session": session,
                "state": values,
                "conversation_log": history,
                "uncommitted_delta": delta.model_dump() if delta else None,
            },
            request_id=request_id,
            target=target,
        )

    def _resolve_resume_as_node(self, question_id: str = "") -> Optional[str]:
        paused = self.runner.paused_node if self.runner else None
        if question_id == "rollback_infeasible" or paused == "rollback_infeasible_approval":
            return "rollback_infeasible_approval"
        if question_id == "hypothesis_limit_hit" or paused == "hypothesis_limit_hit":
            return "hypothesis_generation"
        if question_id == "verification_confirm" or paused == "verification_human_approval":
            return "verification_output"
        return None

    def _build_settings_payload(self) -> Dict[str, Any]:
        cfg = self.db_manager.get_all_config()
        provider = cfg.get("selected_provider", "")
        mode = cfg.get("execution_mode", "cloud")
        masked_api = None
        if mode == "cloud" and provider:
            masked_api = get_masked_key(provider)
        elif mode == "external_local":
            masked_api = get_masked_key("external_local")
        return {
            "theme": cfg.get("theme", "black"),
            "execution_mode": mode,
            "selected_provider": provider,
            "selected_model": cfg.get("selected_model", ""),
            "external_endpoint_url": cfg.get("external_endpoint_url", "http://localhost:11434/v1"),
            "web_search_enabled": cfg.get("web_search_enabled", "true") == "true",
            "offline_tier": cfg.get("offline_tier", ""),
            "offline_model_path": cfg.get("offline_model_path", ""),
            "offline_models_dir": cfg.get("offline_models_dir", str(get_default_models_dir())),
            "terms_accepted": cfg.get("terms_accepted") == "true",
            "terms_accepted_at": cfg.get("terms_accepted_at"),
            "terms_version": cfg.get("terms_version", "1.0"),
            "masked_api_key": masked_api,
            "masked_tavily_key": get_masked_key("tavily"),
        }

    async def _reconcile_orphaned_session(
        self,
        thread_id: str,
        action: str,
        *,
        request_id: Optional[str],
        connection: ServerConnection,
    ) -> None:
        if action == "resume":
            self.db_manager.reconcile_orphaned_session(thread_id, "resume")
            self.active_thread_id = thread_id
            await prepare_post_reboot_resume(
                self.compiled_graph,
                thread_id,
                session_base_dir=self.runtime_deps.session_base_dir,
            )
            await self._send_sync_state(thread_id, request_id=request_id, target=connection)
            self._spawn_graph_task(None, thread_id)
            return

        if action == "rollback":
            snapshot = await self.compiled_graph.aget_state({"configurable": {"thread_id": thread_id}})
            vals = dict(snapshot.values) if snapshot and snapshot.values else {}
            rb_code = str(vals.get("rollback_code") or "").strip()
            if rb_code:
                session_dir = get_session_dir(thread_id, base_dir=self.runtime_deps.session_base_dir)
                await run_phase_with_watchdog(
                    build_powershell_command(rb_code),
                    phase_index=1,
                    total_phases=1,
                    script_text=rb_code,
                    session_dir=session_dir,
                    update_phase_journal=False,
                    subprocess_executor=self.runtime_deps.subprocess_executor,
                )
            self.db_manager.reconcile_orphaned_session(thread_id, "rollback_completed")
            await self._send_envelope(
                SERVER_EVENT_SESSION_END,
                {"summary": f"Orphaned session {thread_id} reconciled and rolled back.", "success": True},
                request_id=request_id,
                target=connection,
            )
            return

        self.db_manager.reconcile_orphaned_session(thread_id, "archive")
        await self._send_envelope(
            SERVER_EVENT_SESSION_END,
            {"summary": f"Orphaned session {thread_id} archived.", "success": True},
            request_id=request_id,
            target=connection,
        )

    async def _handle_download_offline_assets(
        self,
        parsed: DownloadOfflineAssetsPayload,
        request_id: Optional[str],
        connection: ServerConnection,
    ) -> None:
        hw = detect_hardware()
        manifest_res = await self.offline_manifest_manager.afetch_and_verify()
        tier_id = parsed.tier_id or hw.recommended_offline_tier or "vram_4gb"
        models_dir = Path(parsed.storage_dir) if parsed.storage_dir else get_default_models_dir()
        self.db_manager.set_config("offline_models_dir", str(models_dir))

        async def _on_progress(prog: Dict[str, Any]) -> None:
            await self._send_envelope(
                SERVER_EVENT_OFFLINE_DOWNLOAD_PROGRESS,
                prog,
                request_id=request_id,
                target=connection,
            )

        try:
            bundle = await download_offline_assets(
                manifest_res.manifest,
                tier_id,
                hw.preferred_backend,
                runtime_dir=get_default_runtime_dir(),
                models_dir=models_dir,
                staging_dir=get_default_staging_dir(),
                fallback_backend=hw.fallback_backend,
                progress_cb=_on_progress,
            )
            self.db_manager.set_config("offline_tier", tier_id)
            self.db_manager.set_config("offline_model_path", bundle["model_path"])
            self.db_manager.set_config("offline_model_sha256", bundle["model_sha256"])

            launch_res = await self._start_offline_llama_from_db(
                model_path_override=bundle["model_path"],
                expected_model_sha256=bundle["model_sha256"],
            )
            await self._send_envelope(
                SERVER_EVENT_OFFLINE_DOWNLOAD_RESULT,
                {
                    "ok": launch_res.ok,
                    "tier_id": tier_id,
                    "model": bundle["model"],
                    "model_path": bundle["model_path"],
                    "port": launch_res.port,
                    "error": launch_res.error,
                },
                request_id=request_id,
                target=connection,
            )
        except Exception as exc:
            await self._send_envelope(
                SERVER_EVENT_OFFLINE_DOWNLOAD_RESULT,
                {
                    "ok": False,
                    "tier_id": tier_id,
                    "error": str(exc),
                    "guidance": manifest_res.guidance,
                },
                request_id=request_id,
                target=connection,
            )

    async def _handle_upgrade_offline_model(
        self,
        parsed: UpgradeOfflineModelPayload,
        request_id: Optional[str],
        connection: ServerConnection,
    ) -> None:
        if self.runner is not None and self.runner.is_running:
            await self._send_envelope(
                SERVER_EVENT_OFFLINE_DOWNLOAD_RESULT,
                {
                    "ok": False,
                    "error": "Cannot swap offline model while a diagnostic session is running.",
                },
                request_id=request_id,
                target=connection,
            )
            return

        hw = detect_hardware()
        manifest_res = await self.offline_manifest_manager.afetch_and_verify()
        tier_id = parsed.tier_id or hw.recommended_offline_tier or "vram_4gb"
        tier_meta = self.offline_manifest_manager.get_tier(manifest_res.manifest, tier_id)
        if tier_meta is None:
            await self._send_envelope(
                SERVER_EVENT_OFFLINE_DOWNLOAD_RESULT,
                {"ok": False, "error": f"Unknown offline tier: {tier_id}"},
                request_id=request_id,
                target=connection,
            )
            return

        models_dir = (
            Path(parsed.storage_dir)
            if parsed.storage_dir
            else Path(self.db_manager.get_config("offline_models_dir") or get_default_models_dir())
        )
        staging_dir = get_default_staging_dir()
        staged_path = staging_dir / f"upgrade_{tier_id}.gguf"
        active_path = Path(
            self.db_manager.get_config("offline_model_path") or (models_dir / "active_model.gguf")
        )
        expected_sha = str(tier_meta["sha256"])
        expected_size = int(tier_meta.get("size_bytes", 0))

        async def _on_progress(prog: Dict[str, Any]) -> None:
            await self._send_envelope(
                SERVER_EVENT_OFFLINE_DOWNLOAD_PROGRESS,
                prog,
                request_id=request_id,
                target=connection,
            )

        try:
            await download_and_verify_file(
                [str(u) for u in (tier_meta.get("urls") or []) if u],
                staged_path,
                expected_sha,
                expected_size_bytes=expected_size or None,
                staging_dir=staging_dir,
                stage_label=f"upgrade:{tier_id}",
                progress_cb=_on_progress,
            )

            async def _smoke_test_staged(candidate_path: Path) -> bool:
                probe_mgr = LlamaManager(
                    runtime_dir=self.llama_manager.runtime_dir,
                    models_dir=models_dir,
                    staging_dir=staging_dir,
                    process_launcher=self.llama_manager._process_launcher,
                    health_checker=self.llama_manager._health_checker,
                )
                try:
                    probe_res = await probe_mgr.start_with_fallback(
                        candidate_path,
                        preferred_backend=hw.preferred_backend,
                        expected_model_sha256=expected_sha,
                        context_size=int(tier_meta.get("context", 8192)),
                        extra_server_args=tier_meta.get("server_args"),
                    )
                    if not probe_res.ok or probe_res.port is None:
                        return False
                    smoke = await arun_smoke_test(
                        execution_mode="builtin_offline",
                        model_name=str(tier_meta.get("model", tier_id)),
                        api_key=probe_res.api_key or "",
                        port=probe_res.port,
                    )
                    return smoke.ok
                finally:
                    probe_mgr.stop()

            launch_res = await self.llama_manager.safe_replace_model(
                staged_path,
                active_path,
                expected_sha256=expected_sha,
                expected_size_bytes=expected_size or staged_path.stat().st_size,
                smoke_test_fn=_smoke_test_staged,
                preferred_backend=hw.preferred_backend,
            )
            if launch_res.ok:
                self.db_manager.set_config("offline_tier", tier_id)
                self.db_manager.set_config("offline_model_path", str(active_path))
                self.db_manager.set_config("offline_model_sha256", expected_sha)
                self.db_manager.set_config("selected_model", str(tier_meta.get("model", tier_id)))
                if not self.mock_mode:
                    await self.aconfigure_llm_from_db()

            await self._send_envelope(
                SERVER_EVENT_OFFLINE_DOWNLOAD_RESULT,
                {
                    "ok": launch_res.ok,
                    "tier_id": tier_id,
                    "model": tier_meta.get("model", tier_id),
                    "model_path": str(active_path),
                    "port": launch_res.port,
                    "upgraded": True,
                    "error": launch_res.error,
                },
                request_id=request_id,
                target=connection,
            )
        except Exception as exc:
            await self._send_envelope(
                SERVER_EVENT_OFFLINE_DOWNLOAD_RESULT,
                {"ok": False, "tier_id": tier_id, "upgraded": True, "error": str(exc)},
                request_id=request_id,
                target=connection,
            )

    async def _handle_check_offline_model_update(
        self,
        request_id: Optional[str],
        connection: ServerConnection,
    ) -> None:
        hw = detect_hardware()
        manifest_res = await self.offline_manifest_manager.afetch_and_verify()
        rec_tier = self.offline_manifest_manager.select_tier_for_hardware(manifest_res.manifest, hw)
        if rec_tier is None:
            await self._send_envelope(
                SERVER_EVENT_OFFLINE_MODEL_UPDATE_STATUS,
                {
                    "update_available": False,
                    "eligible": False,
                    "message": hw.offline_disabled_reason or "Built-in offline AI ineligible.",
                },
                request_id=request_id,
                target=connection,
            )
            return

        current_sha = self.db_manager.get_config("offline_model_sha256") or ""
        current_path = self.db_manager.get_config("offline_model_path")
        current_size = (
            Path(current_path).stat().st_size
            if current_path and Path(current_path).is_file()
            else 0
        )
        new_size = int(rec_tier.get("size_bytes", 0))
        plan = calculate_upgrade_storage(
            new_model_size_bytes=new_size,
            current_model_size_bytes=current_size,
            free_disk_bytes=hw.disk_free_bytes or None,
        )
        update_available = rec_tier.get("sha256") != current_sha
        await self._send_envelope(
            SERVER_EVENT_OFFLINE_MODEL_UPDATE_STATUS,
            {
                "update_available": update_available,
                "eligible": True,
                "tier_id": rec_tier.get("tier_id"),
                "model": rec_tier.get("model"),
                "manifest_verified": manifest_res.verified,
                "storage_plan": plan.model_dump(),
                "message": (
                    f"Recommended tier {rec_tier.get('tier_id')} ({rec_tier.get('model')}) available "
                    f"({plan.net_difference_label})."
                    if update_available
                    else "Offline model is up to date."
                ),
            },
            request_id=request_id,
            target=connection,
        )

    async def _start_offline_llama_from_db(
        self,
        *,
        model_path_override: Optional[str] = None,
        expected_model_sha256: Optional[str] = None,
        preferred_backend_override: Optional[str] = None,
    ):
        hw = detect_hardware()
        manifest_res = await self.offline_manifest_manager.afetch_and_verify()
        tier_id = (
            self.db_manager.get_config("offline_tier")
            or hw.recommended_offline_tier
            or "vram_4gb"
        )
        tier_meta = self.offline_manifest_manager.get_tier(manifest_res.manifest, tier_id) or {}
        model_path = Path(
            model_path_override
            or self.db_manager.get_config("offline_model_path")
            or (self.llama_manager.models_dir / "active_model.gguf")
        )
        expected_sha = expected_model_sha256 or self.db_manager.get_config("offline_model_sha256")

        # Wire Tier 4 smaller compatible model fallback (`vram_4gb`) when staged/available on disk
        fallback_path: Optional[Path] = None
        if tier_id != "vram_4gb":
            configured_fb = self.db_manager.get_config("offline_fallback_model_path")
            candidate_fb = Path(configured_fb) if configured_fb else (model_path.parent / "vram_4gb.gguf")
            if candidate_fb.is_file() and candidate_fb != model_path:
                fallback_path = candidate_fb

        return await self.llama_manager.start_with_fallback(
            model_path,
            preferred_backend=preferred_backend_override or hw.preferred_backend,
            fallback_model_path=fallback_path,
            expected_model_sha256=expected_sha,
            context_size=int(tier_meta.get("context", 8192)),
            extra_server_args=tier_meta.get("server_args"),
        )

    async def aconfigure_llm_from_db(self) -> None:
        """Async LLM configuration supporting Cloud, External Local, and Built-in Offline."""
        mode = self.db_manager.get_config("execution_mode")
        model = self.db_manager.get_config("selected_model")
        if not mode:
            return
        provider_id = self.db_manager.get_config("selected_provider") or ""
        base_url = self.db_manager.get_config("external_endpoint_url") or ""

        if mode == "builtin_offline":
            if not self.llama_manager.is_running():
                launch_res = await self._start_offline_llama_from_db()
                if not launch_res.ok:
                    await self._send_envelope(
                        SERVER_EVENT_AGENT_QUESTION,
                        {
                            "id": "offline_fallback_failed",
                            "text": f"Built-in offline engine failed to start: {launch_res.error}",
                            "buttons": launch_res.ui_actions or ["Retry with CPU", "Open AI Settings"],
                        },
                    )
                    return
            port = self.llama_manager.port
            api_key = self.llama_manager.api_key or ""
            resolved_model = model or (
                self.llama_manager.active_model_path.name
                if self.llama_manager.active_model_path
                else "active_model.gguf"
            )
            self.runtime_deps.llm = get_chat_model(
                execution_mode="builtin_offline",
                model_name=resolved_model,
                api_key=api_key,
                port=port,
            )
            self.conversation_handler.llm = self.runtime_deps.llm
            return

        if not model:
            return
        self.configure_llm_from_db()

    def configure_llm_from_db(self) -> None:
        """Instantiate runtime LLM from saved app_config & Windows Credential Manager."""
        mode = self.db_manager.get_config("execution_mode")
        model = self.db_manager.get_config("selected_model")
        if not mode or not model:
            return
        provider_id = self.db_manager.get_config("selected_provider") or ""
        base_url = self.db_manager.get_config("external_endpoint_url") or ""
        api_key = ""
        port: Optional[int] = None
        if mode == "cloud" and provider_id:
            api_key = get_api_key(provider_id) or ""
        elif mode == "external_local":
            api_key = get_api_key("external_local") or ""
        elif mode == "builtin_offline":
            if not self.llama_manager.is_running():
                return
            port = self.llama_manager.port
            api_key = self.llama_manager.api_key or ""
        if mode == "cloud" and not api_key:
            return
        self.runtime_deps.llm = get_chat_model(
            execution_mode=mode,
            model_name=model,
            provider_id=provider_id,
            api_key=api_key,
            base_url=base_url,
            port=port,
        )
        self.conversation_handler.llm = self.runtime_deps.llm
