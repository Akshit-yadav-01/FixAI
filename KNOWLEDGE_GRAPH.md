# FixAI Python Backend — Knowledge Graph

Fast-context architectural map of `python version/iteration_2/` for humans and AI agents. Machine-readable counterpart: [`knowledge_graph.json`](knowledge_graph.json).

## Component Dependency Graph

```mermaid
flowchart TD
    Electron["Electron Shell (iteration_2/electron/)"] <-->|"WebSocket WSEnvelope + Bearer/Origin"| Server["backend/server.py"]
    Main["iteration_2/main.py"] --> Server
    Server --> Protocol["backend/protocol.py"]
    Server --> DB["backend/db.py (SQLite WAL)"]
    Server --> Conv["backend/conversation_handler.py"]
    Server --> Graph["backend/graph.py (LangGraph)"]
    Server --> LLM["backend/llm_factory.py"]
    Server --> Llama["backend/llama_manager.py"]
    Server --> Models["backend/models_dev_manager.py"]
    Server --> Manifest["backend/offline_manifest_verifier.py"]
    Server --> ExtLLM["backend/external_llm_manager.py"]

    Graph --> Nodes["backend/nodes.py"]
    Nodes --> State["backend/state.py"]
    Nodes --> Guard["backend/guardrails.py"]
    Nodes --> Runner["backend/runner.py"]
    Nodes --> LLM
    Nodes --> Hardware["backend/hardware.py"]
    Nodes --> Creds["backend/credentials.py"]
    Runner --> Guard
    LLM --> Creds
    LLM --> ExtLLM
    LLM --> Models
    Llama --> Runner
    Llama --> Manifest
```

## Security & Audit Flow
1. `nodes.py` generates diagnostic, snapshot, remediation, rollback, or verification scripts (with conservative investigation-first and last-resort exposure prompts).
2. `guardrails.py` normalizes PowerShell backticks and scans `BANNED_PATTERNS`, `LINUX_BANNED_PATTERNS`, `EXTERNAL_EXPOSURE_PATTERNS`, and `WRITE_MUTATION_PATTERNS`.
3. All 5 security auditors (`security_issues_evidence`, `security_auditor`, `rollback_info_security_auditor`, `rollback_security_auditor`, `verification_security_auditor`) consume `build_security_auditor_inputs()` (**never** `user_steering_notes`) and **fail closed** on any exception or guardrail violation.
4. `runner.py` executes approved scripts inside a sanitized environment with Win32 Job Objects (Windows) or isolated POSIX process groups (Unix), secret redaction, and 10-minute watchdog timeout.

## Key Directories
- `iteration_2/backend/` — Active production backend modules.
- `iteration_2/electron/` — Electron desktop UI (`contextIsolation: true`, `nodeIntegration: false`).
- `iteration_2/config/` — Bundled `models.dev.fallback.json` and signed `offline_manifest.fallback.json`.
- `iteration_2_dev/` — Separate dev-storage copy (not targeted unless explicitly requested).
- `tests/` — Pytest test suite covering guardrails, state invariants, hardware, runner, WS IPC, and E2E flows.
