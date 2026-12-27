"""Typed WebSocket IPC protocol schemas (WSEnvelope + client/server events) for FixAI."""

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class WSEnvelope(BaseModel):
    """Standard bidirectional WebSocket frame envelope with monotonic sequence counter."""

    type: str
    seq: int = 0
    request_id: Optional[str] = None
    payload: Dict[str, Any] = Field(default_factory=dict)


class SequenceCounter:
    """Monotonically increasing frame sequence generator."""

    def __init__(self, start: int = 0) -> None:
        self._seq = start

    @property
    def current(self) -> int:
        return self._seq

    def next(self) -> int:
        self._seq += 1
        return self._seq


# ---------------------------------------------------------------------------
# Client -> Server Event Names & Payload Schemas
# ---------------------------------------------------------------------------

CLIENT_EVENT_START = "start"
CLIENT_EVENT_INTAKE_CHAT = "intake_chat"
CLIENT_EVENT_STOP = "stop"
CLIENT_EVENT_USER_MESSAGE = "user_message"
CLIENT_EVENT_YES_REPLY = "yes_reply"
CLIENT_EVENT_NO_REPLY = "no_reply"
CLIENT_EVENT_RESUME_WITH_CHANGES = "resume_with_changes"
CLIENT_EVENT_RESUME_WITHOUT_CHANGES = "resume_without_changes"
CLIENT_EVENT_PROBLEM_SOLVED = "problem_solved"
CLIENT_EVENT_PROBLEM_NOT_SOLVED = "problem_not_solved"
CLIENT_EVENT_HARDWARE_QUERY = "hardware_query"
CLIENT_EVENT_CATALOG_FETCH = "catalog_fetch"
CLIENT_EVENT_SMOKE_TEST = "smoke_test"
CLIENT_EVENT_SAVE_ONBOARDING_CONFIG = "save_onboarding_config"
CLIENT_EVENT_SET_THEME = "set_theme"
CLIENT_EVENT_GET_SETTINGS = "get_settings"
CLIENT_EVENT_DELETE_API_KEY = "delete_api_key"
CLIENT_EVENT_SAVE_WEB_SEARCH_SETTINGS = "save_web_search_settings"
CLIENT_EVENT_DOWNLOAD_OFFLINE_ASSETS = "download_offline_assets"
CLIENT_EVENT_UPGRADE_OFFLINE_MODEL = "upgrade_offline_model"
CLIENT_EVENT_CHECK_OFFLINE_MODEL_UPDATE = "check_offline_model_update"
CLIENT_EVENT_DETECT_EXTERNAL_SERVERS = "detect_external_servers"
CLIENT_EVENT_SHUTDOWN = "shutdown"
CLIENT_EVENT_RECONCILE_SESSION = "reconcile_session"
CLIENT_EVENT_LIST_SESSIONS = "list_sessions"
CLIENT_EVENT_LOAD_SESSION = "load_session"
CLIENT_EVENT_DELETE_SESSION = "delete_session"
CLIENT_EVENT_SYNC_SESSION_STATE = "sync_session_state"
CLIENT_EVENT_CLOSE_CHECK = "close_check"


class StartPayload(BaseModel):
    problem: str = Field(min_length=1)
    thread_id: Optional[str] = None


class IntakeChatPayload(BaseModel):
    text: str = Field(min_length=1)
    new_session: bool = False


class UserMessagePayload(BaseModel):
    text: str = Field(min_length=1)


class YesReplyPayload(BaseModel):
    question_id: str = ""


class NoReplyPayload(BaseModel):
    question_id: str = ""
    reason: str = ""


class SmokeTestPayload(BaseModel):
    mode: str
    provider_id: str = ""
    model: str
    api_key: str = ""
    base_url: str = ""
    port: Optional[int] = None
    web_search_enabled: bool = False
    tavily_key: str = ""


class SaveOnboardingConfigPayload(BaseModel):
    theme: str
    terms_accepted: bool
    terms_version: str = "1.0"
    mode: str
    provider_id: str = ""
    model: str
    base_url: str = ""
    web_search_enabled: bool = True
    api_key: str = ""
    tavily_key: str = ""
    offline_tier: str = ""
    offline_model_path: str = ""


class SetThemePayload(BaseModel):
    theme: str


class DeleteApiKeyPayload(BaseModel):
    provider: str = Field(min_length=1)


class SaveWebSearchSettingsPayload(BaseModel):
    web_search_enabled: bool = True
    tavily_key: str = ""


class DownloadOfflineAssetsPayload(BaseModel):
    tier_id: Optional[str] = None
    storage_dir: Optional[str] = None


class UpgradeOfflineModelPayload(BaseModel):
    tier_id: Optional[str] = None
    storage_dir: Optional[str] = None


class ReconcileSessionPayload(BaseModel):
    thread_id: str = Field(min_length=1)
    action: str = "archive"  # "resume" | "rollback" | "archive"


class SessionActionPayload(BaseModel):
    thread_id: Optional[str] = None


class SyncSessionStatePayload(BaseModel):
    thread_id: str


# ---------------------------------------------------------------------------
# Server -> Client Event Names
# ---------------------------------------------------------------------------

SERVER_EVENT_NODE_START = "node_start"
SERVER_EVENT_NODE_COMPLETE = "node_complete"
SERVER_EVENT_HYPOTHESIS_UPDATE = "hypothesis_update"
SERVER_EVENT_SOLUTION_UPDATE = "solution_update"
SERVER_EVENT_EVIDENCE_UPDATE = "evidence_update"
SERVER_EVENT_PAUSED = "paused"
SERVER_EVENT_CHAT_REPLY = "chat_reply"
SERVER_EVENT_AGENT_QUESTION = "agent_question"
SERVER_EVENT_RESUMED = "resumed"
SERVER_EVENT_HARDWARE_INFO = "hardware_info"
SERVER_EVENT_CATALOG_DATA = "catalog_data"
SERVER_EVENT_SMOKE_TEST_RESULT = "smoke_test_result"
SERVER_EVENT_SESSIONS_LIST = "sessions_list"
SERVER_EVENT_CLOSE_STATUS = "close_status"
SERVER_EVENT_ERROR = "error"
SERVER_EVENT_SESSION_END = "session_end"
SERVER_EVENT_CLOSE_WARNING = "close_warning"
SERVER_EVENT_STATUS_CHANGE = "status_change"
SERVER_EVENT_SESSION_STATE_SYNC = "session_state_sync"
SERVER_EVENT_REBOOT_REQUIRED = "reboot_required"
SERVER_EVENT_SETTINGS_DATA = "settings_data"
SERVER_EVENT_OFFLINE_DOWNLOAD_PROGRESS = "offline_download_progress"
SERVER_EVENT_OFFLINE_DOWNLOAD_RESULT = "offline_download_result"
SERVER_EVENT_OFFLINE_MODEL_UPDATE_STATUS = "offline_model_update_status"
SERVER_EVENT_EXTERNAL_SERVERS = "external_servers"

NODE_DISPLAY_NAMES: Dict[str, str] = {
    "intake": "Problem Analysis & System Facts",
    "initiator": "Diagnostic Planning",
    "Evidence_SubGraph": "System Evidence Collection",
    "web_search": "Web Knowledge Lookup",
    "hypothesis_generation": "Hypothesis Generation",
    "hypothesis_limit_hit": "Hypothesis Limit Reached",
    "solution_generation": "Solution Planning",
    "script_generation": "Repair Script Synthesis",
    "security_auditor": "Security Audit",
    "rollback_info_collector": "Pre-Repair Snapshot Planning",
    "rollback_info_security_auditor": "Snapshot Security Audit",
    "rollback_info_runner": "Pre-Repair Snapshot Capture",
    "rollback_infeasible_approval": "Rollback Override Approval",
    "rollback_code_generation": "Rollback Script Synthesis",
    "rollback_security_auditor": "Rollback Security Audit",
    "script_completion": "Atomic Phase Packaging",
    "script_runner": "Executing Remediation",
    "code_output": "Execution Result Analysis",
    "auto_rollback": "Automatic Rollback",
    "rollback_failed_report": "Manual Recovery Report",
    "verification_code_gen": "Verification Script Synthesis",
    "verification_security_auditor": "Verification Security Audit",
    "verification_runner": "Running Verification",
    "verification_output": "Verification Summary",
    "verification_human_approval": "Final Confirmation",
}
