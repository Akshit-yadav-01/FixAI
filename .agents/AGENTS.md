# AGENTS.md — FixAI (Python Backend, `iteration_2/`)

Fast orientation guide for coding agents editing the Python version of FixAI.

## Git & PR Workflow (Mandatory)
- **Never push directly to `main`** on `https://github.com/Akshit-yadav-01/FixAI`.
- Push fixes and docs to branch **`python_fixes`** and open a Pull Request to merge into `main`.
- Primary active backend: **`iteration_2/backend/`** (`iteration_2_dev/` is a separate local-storage-path copy).
- Never commit `.env`, `.ipc_secret`, API keys, SQLite DBs, or PowerShell runtime logs.

## Architecture Overview
- **Backend (`iteration_2/backend/`):**
  - `server.py` — Authenticated local WebSocket server (`ws://127.0.0.1:<port>`), Bearer token + Origin validation, `.ipc_secret` handshake.
  - `protocol.py` — Typed `WSEnvelope` and client/server event names.
  - `graph.py` — LangGraph state machine (`AsyncSqliteSaver`), bounded parallel `Evidence_SubGraph` (max 3), mandatory pauses.
  - `nodes.py` — Intake, evidence, hypothesis, solution, script gen, 5 fail-closed security auditors, 3-tier rollback, verification.
  - `state.py` — `TroubleshooterState`, `ConversationDelta`, `build_security_auditor_inputs()` (strips steering notes).
  - `guardrails.py` — Static regex scanner blocking catastrophic PowerShell & Linux commands, detecting backtick obfuscation and external-exposure/port-opening commands (`classify_script_risk`).
  - `runner.py` — 10-minute watchdog, Win32 Job Objects / Unix PGID isolation, secret redaction, ACL/`0600` helpers, reboot handshake.
  - `db.py` — WAL-mode SQLite manager, single-active-session lock, strict `cleanup_session_artifacts()` path boundary check.
  - `credentials.py`, `hardware.py`, `llm_factory.py`, `external_llm_manager.py`, `models_dev_manager.py`, `llama_manager.py`, `offline_manifest_verifier.py`, `conversation_handler.py`.
- **Desktop Shell (`iteration_2/electron/`):** Electron main/preload/renderer (`contextIsolation: true`, `nodeIntegration: false`, `Authorization: Bearer`).
- **Tests (`tests/`):** `test_guardrails.py`, `test_state.py`, `test_hardware.py`, `test_runner_standalone.py`, `test_ws_ipc.py`, `test_drift_fixes.py`, `test_e2e_acceptance.py`.

## Non-Negotiable Security Invariants
1. **No steering leakage:** Security auditors MUST NEVER receive `user_steering_notes`, `user_suggested_hypotheses`, or `user_suggested_solutions`.
2. **Fail closed on audit errors:** All 5 security auditors (`security_issues_evidence`, `security_auditor`, `rollback_info_security_auditor`, `rollback_security_auditor`, `verification_security_auditor`) reject on LLM errors, parse errors, or guardrail hits.
3. **External exposure policy:** Commands opening ports, disabling firewalls, adding port proxies/tunnels, enabling RDP/WinRM/SMB/SSH, or disabling Defender/SELinux/AppArmor are last-resort only and require explicit justification plus follow-up re-close commands.
4. **Path traversal protection:** `cleanup_session_artifacts()` MUST reject `.`, `..`, and any `..` substring, and verify resolved target stays strictly inside `parent` before deleting.
5. **Loopback & TLS hygiene:** `llama_manager.build_launch_command()` strips `--host=`, `--port=`, `--api-key=`, `-b`, `--bind`, etc.; `normalize_base_url()` and `get_chat_model()` enforce `https://` for non-loopback hosts and block link-local metadata (`169.254.0.0/16`, `fe80::/10`); manifest/asset downloads enforce HTTPS-only URLs and size caps; `.ipc_secret` always gets restricted ACL / `0600` permissions.
6. **PowerShell quoting:** Always escape ASCII `'` and Unicode curly single quotes (`\u2018`, `\u2019`, `\u201a`, `\u201b`) when interpolating into single-quoted PowerShell strings.

## Common Edit Locations
| Task | Files |
| --- | --- |
| Update static guardrails / exposure detection | `iteration_2/backend/guardrails.py`, `tests/test_guardrails.py` |
| Harden security auditors / prompts | `iteration_2/backend/nodes.py` |
| Fix session cleanup / DB schema | `iteration_2/backend/db.py` |
| Fix WebSocket auth / Origin / `.ipc_secret` | `iteration_2/backend/server.py` |
| Fix outbound HTTP / SSRF / manifest downloads | `iteration_2/backend/external_llm_manager.py`, `iteration_2/backend/llm_factory.py`, `iteration_2/backend/offline_manifest_verifier.py` |
| Fix llama-server arg filtering / execution sandbox | `iteration_2/backend/llama_manager.py`, `iteration_2/backend/runner.py` |

## Static Checks & Tests
```sh
python3 -m py_compile iteration_2/backend/*.py
pytest tests/
```
