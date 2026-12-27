# FixAI (AITB) — Autonomous Windows Troubleshooting Agent

## System Overview
FixAI is an autonomous, human-steerable Windows troubleshooting application combining an elevated Electron desktop shell with an asynchronous Python LangGraph diagnostic engine (`iteration_2/`).

The active production codebase lives under `iteration_2/`, while the legacy prototype files at the repository root are preserved for historical reference.

## `iteration_2/` Architecture

### Backend (`iteration_2/backend/`)
- `state.py`: Unified `TroubleshooterState`, `Evidence`, `WebSearch`, `HypothesisPhase`, `ConversationDelta`, and `delta_to_state_patch()` enforcing strict separation between subjective `user_steering_notes` (excluded from all security auditors) and objective `user_facts`.
- `guardrails.py`: Pre-execution static PowerShell regex scanner blocking catastrophic disk, volume, registry hive, encoded command, and bootloader operations.
- `hardware.py`: Win32 `GlobalMemoryStatusEx` RAM detection (enforcing the 16 GB Built-in Offline AI gate) and 64-bit DXGI `DedicatedVideoMemory` / vendor detection via `comtypes`.
- `credentials.py`: Windows Credential Manager integration via `keyring` (`pywin32-ctypes`) under `FixAI/APIKey/*`.
- `db.py`: WAL-mode SQLite manager (`%LOCALAPPDATA%\FixAI\fixai.db`) with `idx_single_active` session isolation and crash-lock reconciliation.
- `models_dev_manager.py`, `external_llm_manager.py`, `llm_factory.py`: Unified multi-engine model factory across Cloud BYOK (`models.dev`), External Local Servers (Ollama/LM Studio/LocalAI), and Built-in Offline (`llama.cpp`), plus 1-token smoke tests.
- `offline_manifest_verifier.py` & `llama_manager.py`: Ed25519 signature verification, Zip-Slip validation, GPU-to-CPU fallback ladder, and safe GGUF model replacement.
- `nodes.py`, `graph.py`, `runner.py`: Closed-loop LangGraph workflow with `AsyncSqliteSaver` checkpoints, max-3 concurrent `Evidence_SubGraph` workers, Tavily bypass logic, 3-tier pre-generated rollback invariant, Windows Job Objects (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`), 10-minute per-phase watchdog, safe-stop pausing, and reboot resume handshake (`FixAI_RebootResume`).
- `conversation_handler.py`, `protocol.py`, `server.py`: Single-pass conversation steering and authenticated local WebSocket IPC (`ws://127.0.0.1:<port>` with `.ipc_secret` Bearer auth and monotonic `seq` frames).

### Electron Desktop Shell (`iteration_2/electron/`)
- `main.js` & `preload.js`: Single-instance elevated shell, `.ipc_secret` WebSocket proxy, de-elevated external links (`explorer.exe`), `electron-updater` deferrals during active scripts, and graceful close protection.
- `onboarding/`: 4-step Theme-First setup wizard (Theme Selection, Terms & Safety Notice with alert pulse, Hardware-gated Engine Mode Selection, and Engine/Tavily config with 1-token smoke test).
- `renderer/`: Dual-panel Workbench (`Light`, `Grey`, `Black OLED` themes), iOS-style pill toggles, merged dynamic Stop/Send button, dual Resume buttons, slide-out session sidebar, 6-step spotlight tutorial, and Settings modal.

## Verification & Launch Commands
- **Run Unit & Integration Tests (from repository root):**
  ```powershell
  python -m pytest
  ```
- **Run Standalone CLI Mock Diagnostic:**
  ```powershell
  python iteration_2/main.py --dev --mock-issue "No sound from speakers"
  ```
- **Launch Electron + Backend Shell:**
  ```powershell
  iteration_2\start.bat
  ```
