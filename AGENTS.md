# AGENTS.md

## Overview

TVB Programme Version Tracker: a single-programme digital file version tracker.
- `main.py`: Flask backend + process lifecycle (lock, `data.json`, backups, heartbeat).
- `index.html`: entire frontend (dark theme, inline vanilla JS, no framework/build step).
- `Readme.txt`: packaging notes only.

## Commands

- Run: `python main.py` (requires `flask`).
- Package Windows: `pyinstaller --noconfirm --clean --onedir --name ProgrammeTracker --add-data "index.html;." main.py`
- Package macOS: `pyinstaller --noconfirm --clean --onedir --name ProgrammeTracker --add-data "index.html:." main.py`

## Backend (`main.py`)

- Routes: `/`, `/api/load`, `/api/save`, `/api/status`, `/api/backups`, `/api/backups/<int:slot>/restore`, `/ping`, `/closeall`.
- Runtime files live next to the executable: `data.json` (working data, `schemaVersion` 6) and `backup/backup_XX.json` (cyclic, max 30 slots, `XX` is a zero-padded slot number).
- Startup order: single-instance lock (lockfile + Windows mutex) → init/validate `data.json` → create startup backup → bind **random port** on `127.0.0.1` → heartbeat monitor (first-connect timeout 30s, heartbeat timeout 20s) → backup scheduler (every 10 min) → open browser → serve.
- Save: server-side optimistic concurrency — stale revision returns `409` with `serverRevision`; pass `?force=1` to overwrite. Blank payload cannot overwrite existing programme (`422`).
- Restore: always creates a `pre_restore` backup before replacing data.
- Server binds `127.0.0.1` only; frontend uses relative `/api/*` paths.

## Frontend (`index.html`)

- Single HTML file with inline JS; no build step, framework, or bundler — reload the browser after edits.
- Falls back to localStorage (`programme_tracker_data`) when backend is unreachable; view state key: `programme_tracker_view_state_<appData.id>`.
- Keyboard: `Ctrl+S` save, `Ctrl+Q` save + exit, arrow keys switch version / episode page.

## Domain Rules

- Digital File Number (DFN): exactly 10 digits, unique within an episode, ascending down rows; entering a DFN auto-fills from the previous row and sets condition to "In Use".
- Staff no: 4–5 alphanumeric characters.
- Dates: `D/M/YY` format.
- Statuses: `Audio Sync`, `DI-CG`, `Editing`, `Dubbing`; conditions: `Empty`, `In Use`, `Finished`, `Waiting` (displayed as `Ready`). Legacy `Inuse` normalizes to `In Use`; `Sync` normalizes to `Audio Sync`.
- Versions: auto-assigned per unique DFN within an episode.

## Verification

- No test suite, linter, type checker, CI, or task runner config exists in this repo.
- Verify changes manually by running the app and exercising the API flows above.
