# FixAI (`iteration_2/`)

Autonomous, human-steerable Windows troubleshooting application built with an elevated Electron desktop shell and a Python LangGraph diagnostic engine.

## Structure
- `backend/`: Python LangGraph engine, SQLite WAL state (`db.py`), Windows Credential Manager (`credentials.py`), DXGI hardware detection (`hardware.py`), `models.dev` catalog (`models_dev_manager.py`), Ed25519 manifest verifier (`offline_manifest_verifier.py`), managed `llama.cpp` supervisor (`llama_manager.py`), single-pass conversation steering (`conversation_handler.py`), and authenticated WebSocket IPC (`server.py`).
- `config/`: Bundled fallback catalogs (`models.dev.fallback.json`, `offline_manifest.fallback.json`).
- `electron/`: Desktop shell (`main.js`, `preload.js`), 4-step Theme-First onboarding wizard (`onboarding/`), and Dual-Panel Workbench (`renderer/`).
- `main.py`: Python CLI & WebSocket IPC entry point (`--dev`, `--server`, `--port`, `--resume-session`, `--mock-issue`, `--inject-exit`).

## Running
- **Full Desktop App:** `start.bat` (launches Electron `main.js`, which spawns the Python backend)
- **Backend CLI Mock Run:** `run_backend.bat --dev --mock-issue "No sound from speakers"`
- **Test Suite (from repo root):** `python -m pytest`
