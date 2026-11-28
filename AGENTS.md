# AGENTS.md

## Overview

TVB Programme Version Tracker: a single-programme digital file version tracker.
- `main.py`: Flask backend + process lifecycle (lock, `data.json`, backups, heartbeat).
- `index.html`: entire frontend (dark theme, inline vanilla JS, no framework/build step).
- `Readme.txt`: packaging notes only.

Note: working tree is not clean — `main.py` has uncommitted local changes and `__pycache__/` is untracked.

## Commands

- Run: `python main.py` (requires `flask`).
- Package Windows: `pyinstaller --noconfirm --clean --onedir --name ProgrammeTracker --add-data "index.html;." main.py`
- Package macOS: `pyinstaller --noconfirm --clean --onedir --name ProgrammeTracker --add-data "index.html:." main.py`
- No test suite, linter, type checker, CI, or task runner config exists in this repo.

## Backend (`main.py`)

- Routes: `/`, `/api/load`, `/api/save`, `/api/status`, `/api/backups`, `/api/backups/<int:slot>/restore`, `/ping`, `/closeall`.
- Runtime files live next to the executable: `data.json` (working data, `schemaVersion` 6) and `backup/backup_XX.json` (cyclic, max 30 slots, `XX` is a zero-padded slot number).
- Startup order: single-instance lock (lockfile + Windows mutex) → init/validate `data.json` → create startup backup → bind **random port** on `127.0.0.1` → heartbeat monitor (first-connect timeout 30s, heartbeat timeout 20s) → backup scheduler (every 10 min) → open browser → serve.
- Save: server-side optimistic concurrency — stale revision returns `409` with `serverRevision`; pass `?force=1` to overwrite. Blank payload cannot overwrite existing programme (`422`).
- Restore: always creates a `pre_restore` backup before replacing data.
- Server binds `127.0.0.1` only; frontend uses relative `/api/*` paths.

## Single-instance lock (`main.py`)

- Lock file: `lockfile.lock` next to the executable, content `{pid}|{user}|{status}`.
- Startup flow: acquire → fail: conflict dialog (holder user + status, single enlarged `Exit` button, then end process via `os._exit(0)`) → success: login dialog (User/Machine No free text + Status readonly `Audio Sync / DI-CG / Editing / Dubbing`) → blank user forces exit → else write holder info back to lock file → continue to workspace init.
- Lock acquire retries for 8s (poll every 0.25s); release removes the lock file.
- Lock file handle must be opened without append mode (`r+`) so holder info overwrites cleanly. (`a+` appends and defeats seek+write overwrite.)

## Frontend (`index.html`)

- Single HTML file with inline JS; no build step, framework, or bundler — reload the browser after edits.
- Falls back to localStorage (`programme_tracker_data`) when backend is unreachable; view state key: `programme_tracker_view_state_<appData.id>`.
- Keyboard: `Ctrl+S` save, `Ctrl+Q` save + exit, arrow keys switch version / episode page; shortcut hint table is currently disabled.
- Exit (`⏻ Save and Exit` / `Ctrl+Q`): save via `/api/save`, then POST `/closeall` → `clean_and_exit` → release lock + `os._exit(0)`.

## Domain Rules

- Digital File Number (DFN): exactly 10 digits, unique within an episode, ascending down rows; entering a DFN auto-fills from the previous row and sets condition to "In Use".
- Staff no: 4–5 alphanumeric characters.
- Dates: `D/M/YY` format.
- Statuses: `Audio Sync`, `DI-CG`, `Editing`, `Dubbing`; conditions: `Empty`, `In Use`, `Finished`, `Waiting` (displayed as `Ready`). Legacy `Inuse` normalizes to `In Use`; `Sync` normalizes to `Audio Sync`.
- Versions: auto-assigned per unique DFN within an episode.

## Verification

- No test suite, linter, type checker, CI, or task runner config exists in this repo.
- Quick syntax check: `python -m py_compile main.py`.
- Verify changes manually by running the app and exercising the API flows above.
