"""Primary Python application entry point for FixAI."""

import argparse
import asyncio
import os
from pathlib import Path
import sys
import uuid
from typing import Dict, List, Optional

# Ensure `iteration_2/` is on sys.path when executed as `python iteration_2/main.py`
ITERATION_ROOT = Path(__file__).resolve().parent
if str(ITERATION_ROOT) not in sys.path:
    sys.path.insert(0, str(ITERATION_ROOT))

from backend.credentials import get_api_key
from backend.db import DatabaseManager, get_app_data_dir, get_default_db_path
from backend.graph import build_troubleshooter_graph, open_checkpointer
from backend.nodes import RuntimeDependencies
from backend.runner import (
    GraphRunner,
    PhaseJournal,
    WindowsJobObject,
    get_session_dir,
    log_agent_event,
    prepare_post_reboot_resume,
    setup_agent_logger,
    unregister_reboot_task,
)
from backend.state import TroubleshooterState


def init_developer_tracing(is_dev_mode: bool) -> None:
    """Initialize LangSmith tracing strictly in developer mode."""
    if not is_dev_mode:
        return

    ls_key = get_api_key("langsmith")
    if ls_key:
        os.environ["LANGCHAIN_TRACING_V2"] = "true"
        os.environ["LANGCHAIN_API_KEY"] = ls_key
        os.environ["LANGCHAIN_PROJECT"] = "FixAI-Dev"
        print("[DevMode] LangSmith tracing active.")
    else:
        print("[DevMode] LangSmith key not found in Credential Manager. Tracing disabled.")


def parse_inject_exits(raw_values: Optional[List[str]]) -> Dict[int, int]:
    """Parse `--inject-exit <phase>:<code_int>` specifications."""
    mapping: Dict[int, int] = {}
    for item in raw_values or []:
        if ":" not in item:
            raise ValueError(f"Invalid --inject-exit '{item}'; expected <phase>:<code_int>.")
        phase_str, code_str = item.split(":", 1)
        mapping[int(phase_str)] = int(code_str)
    return mapping


async def run_mock_diagnostic(
    issue: str,
    *,
    db_path: Path,
    inject_exits: Dict[int, int],
    resume_thread_id: Optional[str] = None,
) -> int:
    """Execute a full end-to-end diagnostic run using mock LLM/PowerShell adapters."""
    db_mgr = DatabaseManager(db_path)
    db_mgr.initialize()

    crash_lock = db_mgr.check_crash_lock(resume_thread_id=resume_thread_id)
    if crash_lock.locked and crash_lock.orphaned_session is not None:
        orphaned = crash_lock.orphaned_session
        print(
            f"[CrashLock] Orphaned active session detected (thread_id={orphaned['thread_id']}). "
            "Resume with --resume-session or reconcile before starting a new session."
        )
        return 2

    thread_id = resume_thread_id or f"mock-{uuid.uuid4().hex[:12]}"
    if resume_thread_id:
        unregister_reboot_task(dry_run=True)
        existing = db_mgr.get_session(thread_id)
        if existing is None:
            print(f"[Resume] Session '{thread_id}' not found in database.")
            return 1
    else:
        db_mgr.create_session(
            thread_id=thread_id,
            title=issue[:80],
            engine_used="mock",
            provider_or_model="mock-troubleshooter",
            problem_summary=issue,
            status="active",
        )

    deps = RuntimeDependencies(
        mock_mode=True,
        auto_approve_verification=True,
        inject_exits=inject_exits,
        phase_timeout=10.0,
    )

    async def _on_event(event_type: str, payload: Dict) -> None:
        if event_type == "node_complete":
            print(f"[Node] {payload.get('node')}")
        elif event_type == "paused":
            print(f"[Paused] node={payload.get('node')} reason={payload.get('reason')}")

    async with open_checkpointer(db_path) as checkpointer:
        compiled = build_troubleshooter_graph(checkpointer=checkpointer)
        runner = GraphRunner(compiled, db_manager=db_mgr, on_event=_on_event)

        if resume_thread_id:
            await prepare_post_reboot_resume(compiled, resume_thread_id)

        initial_state = (
            None
            if resume_thread_id
            else TroubleshooterState(
                thread_id=thread_id,
                user_message=issue,
                exact_problem=issue,
                web_search_enabled=False,
            ).model_dump()
        )
        outcome = await runner.run(initial_state, thread_id=thread_id, runtime_deps=deps)

    session_dir = get_session_dir(thread_id)
    journal_state = PhaseJournal(session_dir).read_phase()
    final_state = outcome.final_state or {}

    if outcome.status == "reboot_requested":
        print(f"[Reboot] Session {thread_id} staged reboot handshake at phase {journal_state.get('phase')}.")
        db_mgr.reconcile_orphaned_session(thread_id, "archive")
        return 0

    rb_out = final_state.get("rollback_output") or {}
    if rb_out.get("succeeded"):
        print(f"[Rollback] Automatic rollback restored state cleanly for session {thread_id}.")
        db_mgr.reconcile_orphaned_session(thread_id, "archive")
        return 0

    if final_state.get("problem_resolved") and final_state.get("approved_by_user") is True:
        print(f"[Solved] Issue resolved and verified for session {thread_id}.")
        db_mgr.update_session_status(thread_id, "completed")
        return 0

    print(f"[Ended] status={outcome.status} resolved={final_state.get('problem_resolved')}")
    db_mgr.reconcile_orphaned_session(thread_id, "archive")
    return 1


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="FixAI Python Diagnostic Engine")
    parser.add_argument(
        "--dev",
        action="store_true",
        help="Enable LangSmith developer tracing using Credential Manager token.",
    )
    parser.add_argument(
        "--server",
        action="store_true",
        help="Start the authenticated WebSocket IPC server.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="WebSocket IPC port (0 binds an ephemeral port on 127.0.0.1).",
    )
    parser.add_argument(
        "--resume-session",
        dest="resume_session",
        type=str,
        default=None,
        help="Resume an interrupted/post-reboot session by thread_id.",
    )
    parser.add_argument(
        "--mock-issue",
        dest="mock_issue",
        type=str,
        default=None,
        help="Run a deterministic CLI diagnostic loop for the given issue description.",
    )
    parser.add_argument(
        "--inject-exit",
        dest="inject_exits",
        action="append",
        default=[],
        help="Inject a mock exit code for a phase, formatted as <phase>:<code_int>.",
    )
    parser.add_argument(
        "--db-path",
        dest="db_path",
        type=Path,
        default=None,
        help="Optional SQLite database path override (defaults to %%LOCALAPPDATA%%\\FixAI\\fixai.db).",
    )
    parser.add_argument(
        "--parent-pid",
        dest="parent_pid",
        type=int,
        default=None,
        help="Optional Electron parent PID to watch for clean child termination.",
    )
    return parser


def _is_pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        SYNCHRONIZE = 0x00100000
        WAIT_OBJECT_0 = 0
        handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
        if not handle:
            return False
        try:
            rc = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
            return rc != WAIT_OBJECT_0
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    is_dev_mode = bool(args.dev or os.environ.get("NODE_ENV") == "development")
    init_developer_tracing(is_dev_mode)
    setup_agent_logger()
    log_agent_event("INFO", f"FixAI backend starting (dev={is_dev_mode}, server={args.server})")

    db_path = args.db_path or (
        get_app_data_dir() / "mock_fixai.db"
        if args.mock_issue is not None
        else get_default_db_path()
    )
    inject_exits = parse_inject_exits(args.inject_exits)

    if args.mock_issue is not None:
        return asyncio.run(
            run_mock_diagnostic(
                args.mock_issue,
                db_path=db_path,
                inject_exits=inject_exits,
                resume_thread_id=args.resume_session,
            )
        )

    db_mgr = DatabaseManager(db_path)
    db_mgr.initialize()
    if args.resume_session:
        unregister_reboot_task()

    if args.server or args.port > 0:
        from backend.server import FixAIServer

        async def _serve_forever() -> None:
            job = WindowsJobObject()
            job.assign_pid(os.getpid())
            server = FixAIServer(
                db_path=db_path,
                port=args.port,
                resume_thread_id=args.resume_session,
            )
            bound_port = await server.start()
            log_agent_event("INFO", f"WebSocket server listening on ws://127.0.0.1:{bound_port}")
            print(f"[Server] Listening on ws://127.0.0.1:{bound_port}", flush=True)
            loop = asyncio.get_running_loop()
            stop_future = loop.create_future()

            async def _watch_shutdown() -> None:
                while not stop_future.done():
                    if server._shutdown_event.is_set():
                        stop_future.set_result(None)
                        return
                    if args.parent_pid and not _is_pid_alive(args.parent_pid):
                        stop_future.set_result(None)
                        return
                    await asyncio.sleep(0.25)

            watcher = asyncio.create_task(_watch_shutdown())
            try:
                await stop_future
            finally:
                watcher.cancel()
                log_agent_event("INFO", "Shutting down FixAIServer and flushing SQLite WAL.")
                await server.stop()
                job.close()

        try:
            asyncio.run(_serve_forever())
        except KeyboardInterrupt:
            pass
        return 0

    crash_lock = db_mgr.check_crash_lock(resume_thread_id=args.resume_session)
    if crash_lock.locked and crash_lock.orphaned_session is not None:
        print(
            f"[CrashLock] Orphaned active session: {crash_lock.orphaned_session['thread_id']}. "
            "Use --resume-session <thread_id> to recover."
        )
        return 2

    print("FixAI backend initialized. Pass --server for WebSocket IPC or --mock-issue for CLI diagnostics.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
