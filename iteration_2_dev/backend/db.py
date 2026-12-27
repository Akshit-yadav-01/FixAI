"""Unified SQLite database manager for FixAI (%LOCALAPPDATA%\\FixAI\\fixai.db).

Enforces WAL mode (`PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000`),
single-active-session locking (`idx_single_active`), and crash-lock reconciliation.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any, Dict, Iterator, List, Literal, Optional


VALID_SESSION_STATUSES = ("active", "paused", "completed", "archived")


class ActiveSessionConflictError(RuntimeError):
    """Raised when attempting to start a new session while an active session exists."""

    def __init__(self, active_session: Dict[str, Any]) -> None:
        self.active_session = active_session
        super().__init__(
            f"An active session already exists (thread_id={active_session['thread_id']}). "
            "Resume or reconcile it before starting a new session."
        )


@dataclass(frozen=True)
class CrashLockStatus:
    """Result of checking for orphaned 'active' sessions on startup."""

    locked: bool
    action_required: Optional[str]  # None | "resume" | "reconcile_required"
    orphaned_session: Optional[Dict[str, Any]]


def get_default_storage_root() -> Path:
    """Return the testing/isolated FixAI storage root (FIXAI_STORAGE_DIR or <repo>/dev-v-1)."""
    override = os.environ.get("FIXAI_STORAGE_DIR")
    if override and override.strip():
        return Path(override.strip())
    return Path(__file__).resolve().parent.parent.parent / "dev-v-1"


def get_app_data_dir() -> Path:
    """Return the FixAI local application data directory (dev-v-1)."""
    return get_default_storage_root()


def get_program_data_dir() -> Path:
    """Return the FixAI program data directory (dev-v-1)."""
    return get_default_storage_root()


def get_default_db_path() -> Path:
    """Return the default path to fixai.db."""
    return get_app_data_dir() / "fixai.db"


def cleanup_session_artifacts(
    thread_id: str,
    *,
    session_base_dir: Optional[Path] = None,
    program_data_dir: Optional[Path] = None,
) -> None:
    """Remove per-session dev-v-1/sessions/<id> and dev-v-1/staging/<id>."""
    if not thread_id or not re.fullmatch(r"[A-Za-z0-9._-]+", thread_id):
        return
    data_root = Path(session_base_dir) if session_base_dir is not None else get_app_data_dir()
    session_dir = data_root / "sessions" / thread_id
    if session_dir.exists():
        shutil.rmtree(session_dir, ignore_errors=True)

    pd_root = (
        Path(program_data_dir)
        if program_data_dir is not None
        else get_program_data_dir()
    )
    t3_dir = pd_root / "staging" / thread_id
    if t3_dir.exists():
        shutil.rmtree(t3_dir, ignore_errors=True)


class DatabaseManager:
    """Manages SQLite schema, pragmas, sessions, config, conversation logs, and crash locks."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else get_default_db_path()
        self._initialized = False

    def ensure_parent_dir(self) -> None:
        """Create the database parent directory if it does not exist."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a configured SQLite connection with WAL mode and busy timeout."""
        self.ensure_parent_dir()
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=FULL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        """Create all FixAI tables and partial unique indexes idempotently."""
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("BEGIN;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS app_config (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chat_sessions (
                        thread_id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        problem_summary TEXT,
                        status TEXT NOT NULL,
                        engine_used TEXT NOT NULL,
                        provider_or_model TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )
                # Migrate legacy `session_id` column to `thread_id` if present
                cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(chat_sessions);").fetchall()
                }
                if "session_id" in cols and "thread_id" not in cols:
                    conn.execute("ALTER TABLE chat_sessions RENAME COLUMN session_id TO thread_id;")
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_single_active
                    ON chat_sessions(status) WHERE status = 'active';
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS conversation_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        thread_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        buttons_json TEXT,
                        turn_index INTEGER NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS conversation_delta (
                        thread_id TEXT PRIMARY KEY,
                        delta_json TEXT NOT NULL,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        self._initialized = True

    def _ensure_initialized(self) -> None:
        if not self._initialized:
            self.initialize()

    # ------------------------------------------------------------------
    # Crash-lock reconciliation & session lifecycle
    # ------------------------------------------------------------------

    def get_active_session(self) -> Optional[Dict[str, Any]]:
        """Return the single active session row, if one exists."""
        self._ensure_initialized()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE status = 'active' LIMIT 1;"
            ).fetchone()
            return dict(row) if row is not None else None

    def check_crash_lock(self, resume_thread_id: Optional[str] = None) -> CrashLockStatus:
        """Inspect for an orphaned 'active' session on startup.

        If an orphaned 'active' row exists on normal boot without a matching
        `--resume-session <thread_id>`, this preserves the lock (`locked=True`)
        and requires the user to resume or roll back that incomplete session
        before starting any new session.
        """
        active = self.get_active_session()
        if active is None:
            return CrashLockStatus(locked=False, action_required=None, orphaned_session=None)

        if resume_thread_id and active["thread_id"] == resume_thread_id:
            return CrashLockStatus(locked=False, action_required="resume", orphaned_session=active)

        return CrashLockStatus(
            locked=True,
            action_required="reconcile_required",
            orphaned_session=active,
        )

    def create_session(
        self,
        thread_id: str,
        title: str,
        engine_used: str,
        provider_or_model: str,
        problem_summary: Optional[str] = None,
        status: str = "active",
    ) -> Dict[str, Any]:
        """Insert a new session row, enforcing single-active-session isolation."""
        if status not in VALID_SESSION_STATUSES:
            raise ValueError(f"Invalid session status: {status}")

        self._ensure_initialized()
        if status == "active":
            existing_active = self.get_active_session()
            if existing_active is not None:
                raise ActiveSessionConflictError(existing_active)

        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO chat_sessions (
                        thread_id, title, problem_summary, status, engine_used, provider_or_model
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (thread_id, title, problem_summary, status, engine_used, provider_or_model),
                )
                row = conn.execute(
                    "SELECT * FROM chat_sessions WHERE thread_id = ?;",
                    (thread_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return dict(row)
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK;")
                active = self.get_active_session()
                if active is not None and status == "active":
                    raise ActiveSessionConflictError(active) from exc
                raise
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def reconcile_orphaned_session(
        self,
        thread_id: str,
        resolution: Literal["resume", "rollback_completed", "archive"],
    ) -> Optional[Dict[str, Any]]:
        """Explicitly resolve an orphaned active session after crash/reboot inspection."""
        self._ensure_initialized()
        session = self.get_session(thread_id)
        if session is None:
            return None

        if resolution == "resume":
            return self.update_session_status(thread_id, "active")
        if resolution == "rollback_completed":
            return self.update_session_status(thread_id, "completed")
        if resolution == "archive":
            return self.update_session_status(thread_id, "archived")
        raise ValueError(f"Unsupported reconciliation resolution: {resolution}")

    def update_session_status(
        self,
        thread_id: str,
        status: str,
        problem_summary: Optional[str] = None,
        title: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Update session status and optional problem summary/title."""
        if status not in VALID_SESSION_STATUSES:
            raise ValueError(f"Invalid session status: {status}")

        self._ensure_initialized()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                clauses = ["status = ?", "updated_at = CURRENT_TIMESTAMP"]
                params: List[Any] = [status]
                if problem_summary is not None:
                    clauses.append("problem_summary = ?")
                    params.append(problem_summary)
                if title is not None:
                    clauses.append("title = ?")
                    params.append(title)
                params.append(thread_id)
                conn.execute(
                    f"UPDATE chat_sessions SET {', '.join(clauses)} WHERE thread_id = ?;",
                    tuple(params),
                )
                row = conn.execute(
                    "SELECT * FROM chat_sessions WHERE thread_id = ?;",
                    (thread_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return dict(row) if row is not None else None
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK;")
                active = self.get_active_session()
                if active is not None and status == "active":
                    raise ActiveSessionConflictError(active) from exc
                raise
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_session(self, thread_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single session by thread_id."""
        self._ensure_initialized()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE thread_id = ?;",
                (thread_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_sessions(self) -> List[Dict[str, Any]]:
        """List all sessions ordered by most recently updated."""
        self._ensure_initialized()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_sessions ORDER BY updated_at DESC, created_at DESC;"
            ).fetchall()
            return [dict(row) for row in rows]

    def delete_session(
        self,
        thread_id: str,
        *,
        session_base_dir: Optional[Path] = None,
        program_data_dir: Optional[Path] = None,
    ) -> bool:
        """Delete a session, its conversation rows, and its on-disk session/staging directories."""
        self._ensure_initialized()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute("DELETE FROM conversation_log WHERE thread_id = ?;", (thread_id,))
                conn.execute("DELETE FROM conversation_delta WHERE thread_id = ?;", (thread_id,))
                cursor = conn.execute("DELETE FROM chat_sessions WHERE thread_id = ?;", (thread_id,))
                conn.execute("COMMIT;")
                deleted = cursor.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        cleanup_session_artifacts(
            thread_id,
            session_base_dir=session_base_dir,
            program_data_dir=program_data_dir,
        )
        return deleted

    # ------------------------------------------------------------------
    # app_config
    # ------------------------------------------------------------------

    def get_config(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """Get a configuration value from app_config."""
        self._ensure_initialized()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_config WHERE key = ?;",
                (key,),
            ).fetchone()
            return str(row["value"]) if row is not None else default

    def set_config(self, key: str, value: str) -> None:
        """Upsert a key-value pair into app_config."""
        self._ensure_initialized()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO app_config (key, value, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (key, value),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_all_config(self) -> Dict[str, str]:
        """Return all app_config entries as a dictionary."""
        self._ensure_initialized()
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM app_config;").fetchall()
            return {str(row["key"]): str(row["value"]) for row in rows}

    # ------------------------------------------------------------------
    # conversation_log & conversation_delta
    # ------------------------------------------------------------------

    def append_conversation_turn(
        self,
        thread_id: str,
        role: str,
        content: str,
        turn_index: int,
        buttons: Optional[List[Dict[str, Any]]] = None,
    ) -> int:
        """Append a chat turn to conversation_log and return its row id."""
        self._ensure_initialized()
        buttons_json = json.dumps(buttons) if buttons is not None else None
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO conversation_log (thread_id, role, content, buttons_json, turn_index)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (thread_id, role, content, buttons_json, turn_index),
                )
                conn.execute("COMMIT;")
                return int(cursor.lastrowid)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_conversation_log(self, thread_id: str) -> List[Dict[str, Any]]:
        """Retrieve ordered conversation history for a session."""
        self._ensure_initialized()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, thread_id, role, content, buttons_json, turn_index, created_at
                FROM conversation_log
                WHERE thread_id = ?
                ORDER BY turn_index ASC, id ASC;
                """,
                (thread_id,),
            ).fetchall()
            result: List[Dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                if item["buttons_json"]:
                    item["buttons"] = json.loads(item["buttons_json"])
                else:
                    item["buttons"] = None
                result.append(item)
            return result

    def save_conversation_delta(self, thread_id: str, delta_json: str) -> None:
        """Persist or overwrite the uncommitted steering delta for a thread."""
        self._ensure_initialized()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO conversation_delta (thread_id, delta_json, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        delta_json = excluded.delta_json,
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (thread_id, delta_json),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_conversation_delta(self, thread_id: str) -> Optional[str]:
        """Return uncommitted delta JSON for a thread, if present."""
        self._ensure_initialized()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT delta_json FROM conversation_delta WHERE thread_id = ?;",
                (thread_id,),
            ).fetchone()
            return str(row["delta_json"]) if row is not None else None

    def clear_conversation_delta(self, thread_id: str) -> bool:
        """Delete the uncommitted delta for a thread."""
        self._ensure_initialized()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cursor = conn.execute(
                    "DELETE FROM conversation_delta WHERE thread_id = ?;",
                    (thread_id,),
                )
                conn.execute("COMMIT;")
                return cursor.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    # ------------------------------------------------------------------
    # WAL maintenance
    # ------------------------------------------------------------------

    def wal_checkpoint(
        self, mode: Literal["PASSIVE", "FULL", "RESTART", "TRUNCATE"] = "FULL"
    ) -> tuple[int, int, int]:
        """Flush SQLite WAL frames to the main database file."""
        self._ensure_initialized()
        with self.connect() as conn:
            row = conn.execute(f"PRAGMA wal_checkpoint({mode});").fetchone()
            return (int(row[0]), int(row[1]), int(row[2]))
