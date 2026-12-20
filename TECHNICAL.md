# Smart Backup Manager — Technical documentation

Version 1.2.1 · Developed and owned by Claudification by Muni

This document explains how Smart Backup Manager is built, so a developer can change, tune or extend it.
For how to *use* the app, see the user manual: [smartbackup/ui/help/user-manual.html](smartbackup/ui/help/user-manual.html)
(also opened by the **Help** button on the Dashboard). For a short overview and the API list, see [README.md](README.md).

---

## 1. Overview

Smart Backup Manager makes incremental, never-deleting backups of chosen folders from Mac and Windows computers
to one external drive (exFAT recommended, so both systems can share it).

| Layer | What | Where |
|---|---|---|
| Engine | Scan, diff, copy, record, verify, restore. Pure Python standard library. | `smartbackup/core/` |
| OS layer | Everything that differs between macOS and Windows | `smartbackup/core/system/` |
| Local server | FastAPI app on `127.0.0.1`, token-protected; runs one job at a time in a thread; streams progress as Server-Sent Events | `smartbackup/server/` |
| UI | Static HTML/CSS/JS (ES modules, no build step, no framework), shown in a native window by pywebview | `smartbackup/ui/` |
| Entry points | App launcher (`main.py`), command line (`cli.py`) | `smartbackup/` |
| Packaging | PyInstaller scripts for a Mac `.app`/`.dmg` and a Windows `.exe` folder | `packaging/` |
| Tests | pytest: units, scenarios with fault injection, API, cross-platform, resume, status file | `tests/` |

Design principles that the code relies on — keep them when changing things:

1. **The drive is self-describing.** Everything needed to understand and resume a backup lives on the drive
   (`SmartBackup/.sbm/manifest.db`, `backup-status.json`, `backup-id.json`). The computer only stores settings.
2. **Never delete, never half-write.** Files deleted at the source are kept; replaced copies move to `versions/`;
   every copy goes through a temp file and an atomic rename.
3. **The manifest is the source of truth.** Each file is marked `pending` before it is copied and `backed_up` after,
   so any interruption is recoverable by simply running again.
4. **Never write to a vanished drive.** Files written mid-run on the drive must not recreate folders
   (`write_json_atomic(..., create_dirs=False)`), or an unplugged drive's path would be recreated on the
   computer's own disk (`/Volumes/<name>`), and the real drive would then mount as `<name> 1`.
5. **The UI never blocks the engine.** Progress goes through events; a broken listener cannot stop a backup.

---

## 2. Repository layout

```
Backup Manager/
  pyproject.toml                 package metadata, version, dependencies, entry points
  README.md                      overview, CLI, API table, drive layout
  TECHNICAL.md                   this document
  packaging/
    launcher.py                  PyInstaller entry → smartbackup.main.main(); gives a windowed Windows .exe
                                 output streams (→ %APPDATA%\SmartBackup\app-output.log)
    macos/build_macos.sh         builds dist/Smart Backup Manager.app and dist/SmartBackupManager-mac.dmg
    windows/build_windows.ps1    builds dist\SmartBackupManager\SmartBackupManager.exe
  smartbackup/
    __init__.py                  APP_NAME, __version__ ("1.2.1"), DEVELOPER
    main.py                      starts uvicorn + pywebview window; Exit hook; folder-picker bridge
    cli.py                       `smartbackup` command line
    core/
      config.py                  constants, default exclusions, BackupPaths (drive layout), Settings, backup id
      scanner.py                 walk a source folder → FileRecord(rel_path, size, mtime_ns, ctime_ns)
      differ.py                  compare scan with manifest → new / modified / retry / check / unchanged / missing
      copier.py                  safe_copy: temp file + hash + fsync + verify source + atomic rename; resumable
      manifest.py                SQLite manifest (schema v3) and migrations
      runner.py                  BackupJob: one backup run end to end
      status.py                  backup-status.json (per-computer live status on the drive)
      verifier.py                quick / full verification
      comparer.py                Compare two folders: walk both, classify every file, per-folder rollup, report
      syncer.py                  Copy / Merge after a comparison: plan + safe copy, old versions to .compare-replaced
      restorer.py                browse and restore
      drive.py                   free space, availability, case sensitivity, find drive by backup id
      names.py                   file-name encoding for exFAT/Windows, computer-name sanitising
      errors.py                  exception types with user-facing messages
      system/                    __init__.py picks macos.py or windows.py; common.py (DriveInfo)
    server/
      app.py                     create_app(): all HTTP endpoints, drive resolution, state
      jobs.py                    JobManager: one job at a time, background thread, cancel
      events.py                  EventBus + SSE stream
    ui/
      index.html, style.css      shell and design tokens
      app.js                     router, shared state, live progress, modals, toasts, Help/About/Exit
      api.js                     fetch wrapper with token, SSE listener
      util.js                    formatting helpers, badges, icons
      screens/                   dashboard, contents, history, settings, wizard (setup), preview, pickers, compare
      help/user-manual.html      the user manual (self-contained page)
      vendor/                    fonts (incl. a Material Symbols *subset*: only icons the app uses)
  tests/                         conftest.py + test_*.py
```

---

## 3. Data on the drive

```
<drive>/SmartBackup/
  backup-status.json                    live/last status per computer (human-readable)       core/status.py
  data/<Computer>/<Folder>/...          current copy of every file (names encoded, see §8)   BackupPaths.data_file
  .sbm/
    manifest.db                         SQLite: sources, runs, files                         core/manifest.py
    backup-id.json                      {"backup_id": uuid, "created_at"}                    config.ensure_backup_id
    config.json                         per computer: sources, exclusions, system            runner._record_plan
    versions/<YYYY-MM-DD_HHMMSS>/<Computer>/<Folder>/...   replaced copies (kept forever)    BackupPaths.version_file
    logs/run-NNNN.log, verify-*.log     plain-text logs (paths, sizes, errors; never contents)
```

Temp files live next to their destination inside `data/`: `.<sha1(name)[:16]>.sbm-tmp` and, for resumable
large copies, `.<same>-part.sbm-tmp` (checkpoint record). Both end in `TMP_SUFFIX`, so the default exclusion
`*.sbm-tmp` and every cleanup see them.

### 3.1 Manifest schema (v3)

```sql
sources(id, computer, path, alias UNIQUE, UNIQUE(computer, path))
  -- alias = "<Computer>/<folder name>" (+ "-2", "-3" when taken); the folder under data/
runs(id, computer, started_at, finished_at, status, kind,
     new_count, modified_count, skipped_count, error_count, bytes_copied)
  -- status: running | completed | cancelled | failed ; kind: full | incremental
files(id, source_id, rel_path, size, mtime_ns, ctime_ns, sha256, state, last_run_id, last_error,
      UNIQUE(source_id, rel_path))
  -- rel_path: original name, "/"-separated ; sha256: hash of the copy on the drive
  -- state: pending | backed_up | failed | missing_at_source
```

`PRAGMA user_version` holds the schema version. `Manifest._migrate()` upgrades old drives in place
(v1→v2 added computers and `last_error`; v2→v3 added `ctime_ns`) and refuses a newer schema
("made by a newer version"). **To change the schema:** bump `SCHEMA_VERSION`, add the column to `SCHEMA`,
add a `MIGRATE_n_TO_n+1` script and a step in `_migrate`, and add a test like `test_v2_manifest_gets_ctime_column`.

File state machine:

```
           scan finds new/changed/retry ─► pending ──copy ok──► backed_up ◄── reappears unchanged ──┐
                                             │                     │                               │
                                       copy error                gone from source           missing_at_source
                                             ▼                     └────────────────────────────────┘
                                           failed ──(next run: retry)──► pending
```

### 3.2 backup-status.json

```json
{ "format": 1, "about": "...", "backup_id": "…", "updated_at": "…",
  "computers": { "<Computer>": {
      "state": "running|completed|cancelled|failed|interrupted", "phase": "starting|scanning|checking|copying|null",
      "run_id": 12, "kind": "incremental", "started_at": "…", "updated_at": "…", "finished_at": "…|null",
      "message": "…|null", "sources": ["/Users/me/Documents"],
      "progress":  {"files_total": 0, "files_done": 0, "bytes_total": 0, "bytes_done": 0, "current_file": "…"},
      "remaining": {"files": 0, "bytes": 0, "failed": 0},
      "counts": {"new_count": 0, "modified_count": 0, "skipped_count": 0, "error_count": 0, "bytes_copied": 0},
      "last_completed_at": "…", "last_completed_run_id": 11, "resumed_from_run_id": 11,
      "interrupted_detected_at": "…" } } }
```

Written by `StatusWriter` (in `runner.py`): at `start()`, as a heartbeat at most every `HEARTBEAT_SECONDS` from
`BackupJob._emit` → `_heartbeat`, and at the end in `execute()`'s `finally`. Never raises (a status write failure
must not fail a backup). The plug-in check is `server/app.py: check_status_file()`: a `running` section older than
`STALE_SECONDS` while no backup job runs here is rewritten as `interrupted`. The resume banner's *state* comes
from this file; its *counts* come from the manifest (`Manifest.pending_summary`). Backups without the file fall
back to the manifest's last run.

---

## 4. A backup run (core/runner.py)

`BackupJob(destination, sources, exclusions, on_event, cancel, computer)`

### 4.1 `start()` — fast, synchronous (called by the API before returning 202)
1. `_check_destination()`: drive folder exists and is writable; there are sources.
2. `paths.ensure()` creates `SmartBackup/data`, `.sbm`, `versions`, `logs`.
3. `ensure_backup_id()` — gives the backup its id (once).
4. Open the manifest; remember whether the previous run was unfinished.
5. `recover()`: runs still `running` become `failed`; leftover temp files are removed
   **except checkpointed partials** (`clean_temp_files(keep_partials=True)`).
6. `kind` = `incremental` if this computer has a completed run, else `full`. Create the run row.
7. Open the run log; `StatusWriter.begin()`.

### 4.2 `execute()` — the long part (runs in the job thread)
1. **Plan** (`_plan`) per source: register it (`ensure_source` → alias), **scan** (`scanner.scan`), load its manifest
   rows, **diff** (`differ.diff`), and on case-insensitive drives drop name collisions.
2. **Record the plan** (`_record_plan`): mark `missing_at_source`, restore `reappeared`, set every file to copy
   to `pending` (committed *before* copying — this is what makes resume work), fill missing `ctime_ns`,
   write `.sbm/config.json`.
3. **Check** (`_check_changed`): files whose size and mtime are unchanged but whose ctime moved are read and
   hashed; identical → only the ctime is recorded; different → added to the copy list as `modified`.
4. **Space check**: bytes to copy + `SPACE_HEADROOM` must fit, otherwise `InsufficientSpace` before copying.
5. **Copy** (`_copy_all`), sorted by path, for each file:
   - `_already_copied()`: a `retry` file whose copy is already on the drive with the same size and date (± 2 s)
     is hashed and recorded without copying (covers a lost manifest commit after an unplug).
   - otherwise `safe_copy(..., resumable=True, existing_sha=…, check_existing=…)`; on `SourceChanged` retry once,
     then defer to the next run.
   - success → `mark_backed_up` (size, mtime, ctime, sha256); error → `mark_failed` with a readable reason.
   - `ENOSPC` → `InsufficientSpace`; meta folder gone → `DriveUnavailable` (unplugged).
   - commit every `COMMIT_EVERY_FILES` files or `COMMIT_EVERY_SECONDS`.
6. **Finish** (always, in `finally`): commit, `finish_run(status, counts)`, `StatusWriter.finish(...)`, close log.
   If the previous run was unfinished and this one completed, remove any temp files left over.

Status values: `completed`, `cancelled` (Stop / Exit), `failed` (with `message`). A run whose process died stays
`running` in the manifest; the API shows it as `interrupted` (`present_run`) and the next `start()` marks it `failed`.

### 4.3 Change detection (core/differ.py)

| Manifest row vs scan | Result |
|---|---|
| no row | `new` → copy |
| state `pending` / `failed` | `retry` → copy (or recover, see above) |
| size or mtime differ | `modified` → copy, old copy to `versions/` (unless contents identical) |
| row `missing_at_source`, file back unchanged | `reappeared` → `backed_up`, no copy |
| same size+mtime, row has no ctime, or one of the other kind (Windows: negated change time vs an older positive creation time) | unchanged; ctime recorded (`ctime_fill`) |
| same size+mtime, ctime differs | `check` → hash source, compare with recorded sha256 |
| same | unchanged |
| row, but file not scanned | `missing` → `missing_at_source` (not if under an unreadable folder) |

Only stat data is compared during the scan; files are read only to copy or to check.

### 4.4 Safe, resumable copy (core/copier.py — `safe_copy`)
1. `stat` the source (`before`).
2. If `resumable` and size ≥ `RESUME_MIN_SIZE`, and a part file matches this exact source version
   (size + mtime), truncate the temp file to the checkpointed length, re-hash that prefix, and continue from there.
3. Stream in `CHUNK_SIZE` chunks into the temp file while hashing; stop with `SourceChanged` if it grows.
   Every `RESUME_CHECKPOINT` bytes: `fsync` + write the part file (`{"size","mtime_ns","good"}`).
4. `fsync`, re-`stat` the source; any change → `SourceChanged`.
5. If the destination exists: move it to `versions/<run time>/…` — **unless** it already holds exactly the new
   contents (`existing_sha` equal, or `check_existing` and an identical re-hash).
6. Atomic `os.replace(tmp, dst)`, copy timestamps/permissions (best effort on exFAT), `fsync` the folder.
7. On failure the temp file is removed — except a checkpointed resumable one (not on `SourceChanged`).

Restore uses the same function without `resumable`.

### 4.5 Drive identity (server/app.py — `resolve_drive`)
Settings keep `destination` (a path) and `backup_id`. On every state request and before every action:
- path available and its `backup-id.json` matches (or settings have no id yet) → use it; an older backup with a
  manifest but no id is given one and adopted;
- path available but a different/no id → **wrong drive**: not connected, with a `problem` message;
- otherwise look through `list_drives()` for the drive whose backup has our id (macOS `KMUNI 1`, new Windows letter)
  and update `destination`.
Choosing a drive in Settings (`PUT /api/settings`) resets `backup_id` to that drive's id (or none, for a new backup).

### 4.6 Compare two folders and Copy / Merge (core/comparer.py, core/syncer.py)
Independent of the backup: two arbitrary folders, no drive or manifest involved.

- **`Comparison(source, destination, mode, ignore_system).run()`**. `validate_pair` refuses the same folder or nested
  folders. `walk()` lists both trees with `os.scandir`: symlinks are recorded, never followed, and cloud
  placeholders are marked. Every path in the union is then classified as `identical`, `different`, `missing`
  (source only), `extra` (destination only), `type_mismatch`, `error` or `skipped` (cloud-only).
  - *full*: same-size pairs are hashed with `sha256_file`, both sides in parallel (2 threads).
  - *quick*: size + mtime (±2 s).
  - Results: `items` (one per file or link), `folders` (each folder's presence plus recursive counts),
    `summary` (counts, bytes, verdict `identical` / `complete_with_extras` / `differences` / `incomplete`).
  - `export()` writes the CSV and TXT. `SYSTEM_PATTERNS` are skipped when `ignore_system` is on; `SAFETY_DIR` is
    always skipped.
- **`plan(comparison, direction, scope)`** turns a *completed* comparison into actions and writes nothing.
  - Actions: `mkdir` (missing folders), `copy` (only on the from-side) and `replace` (`different`).
  - Each `replace` gets a `warning` when the target's version is newer or the incoming one is smaller.
  - `type_mismatch`, `error` and `skipped` items are listed as skipped.
- **`Sync(...).run()`** checks free space, creates folders, then copies each file with the unchanged `safe_copy`.
  - A replaced file goes to `version_path=<to>/.compare-replaced/<stamp>/<rel>`, so the old version is kept.
  - A target that appeared since the comparison is skipped, never overwritten. Links are recreated with `os.symlink`.
  - Nothing is deleted. A `copy-log.txt` is written next to the replaced files.
- Events (`job: "compare"`): `compare` (phases `scan_source`, `scan_destination`, `contents`), `compare_done`,
  `sync` (phase `copy`) and `sync_done`. The app shell's `track()` ignores them; the Compare screen listens itself.

---

## 5. Server and API (smartbackup/server)

`create_app(store, token, ui_dir, on_quit)` builds the FastAPI app. Security: bound to `127.0.0.1`,
`TrustedHostMiddleware` (localhost only), and every `/api/*` call needs the per-launch token
(`X-SBM-Token` header or `?token=`). `main.py` creates the token and puts it in the window's URL once; `api.js`
stores it and removes it from the address bar.

`JobManager` (jobs.py) allows one job at a time (`backup`, `verify`, `restore`, `preview`, `eject`); others get 409.
`start(kind, work, prepare)` runs `prepare` synchronously (errors reach the caller) and `work` in a daemon thread.
Cancel sets the job's `threading.Event`; engines check it between chunks.

`EventBus` (events.py) fans out event dicts from worker threads to SSE subscribers (`GET /api/events`); a slow
client drops old progress, never the newest. Event types: `scan`, `check`, `copy`, `verify`, `restore`, `error`, `done`.

Endpoints (see README for the full table): state, drives, settings, sources, preview, runs (start/cancel/list/log),
failures, events, verify, browse, restore, file (streamed with Range), reveal, eject, and:

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/about` | name, version, developer/owner, OS, Python |
| POST | `/api/help/open` | open the user manual in the default browser |
| POST | `/api/app/quit` | body `{"stop_job": bool}`; 409 if a job runs and `stop_job` is false; otherwise cancels the job, waits up to `QUIT_JOB_WAIT_SECONDS` for it to record where it stopped, then calls `on_quit` |

Compare and Copy / Merge use a **second** `JobManager` (`app.state.compares`, kinds `compare` and `sync`), so they
never block or appear in the backup job; the last `Comparison` (`compare_state["last"]`) and copy result are kept
in memory for paging, export and copying (lost when the app closes). Endpoints: `POST /api/compare`,
`GET /api/compare`, `GET /api/compare/folders|files` (filters `status`, `q`, `folder`, paging),
`POST /api/compare/export`, `POST /api/compare/sync/preview`, `POST /api/compare/sync`, `POST /api/compare/cancel`.

`POST /api/pick-folder` opens the window's native folder dialog. pywebview's JavaScript API cannot be used, because
it builds its functions with `new Function()`, which the page's CSP (`script-src 'self'`, no `'unsafe-eval'`) blocks.
`main.py` sets `app.state.pick_folder = bridge.pick_folder` once the window exists. Without a window it returns
`available: false`, and `pickers.js` falls back to its path box.

`GET /api/state` is the UI's main poll (every 5 s when idle): drive (`connected`, `problem`, space, format),
backup totals, last run, `status_file` section, `unfinished` (resume banner), sources with per-folder stats, current job.

### Application lifecycle (main.py)
uvicorn runs in a thread; pywebview opens the window (`webview.start()` blocks until it closes). `quit_app()` —
passed to `create_app` as `on_quit` — sets `server.should_exit` and destroys the window. Without pywebview the
default browser is used and Exit stops the server. `--no-window` serves only; `--insecure-no-token` is for development.

---

## 6. UI (smartbackup/ui)

No build step: edit the files and reload. `app.js` owns shared state (`store.state` from `/api/state`, `store.job`
from events), routing (`#/dashboard`, `#/contents`, `#/history`, `#/settings`, `#/setup`), `modal()`,
`confirmDialog()`, `toast()`, and the shared actions `backupNow`, `startVerify`, `stopJob`, `openHelp`,
`openAbout`, `exitApp`. Each screen exports `mount(root)` returning an unmount function, and re-renders on
`on("state")` / `on("job")`.

| Screen | File | Notes |
|---|---|---|
| Dashboard | `screens/dashboard.js` | header buttons Help / Verify / Back up now / Exit; banners (drive, wrong drive, resume); job card; live transfer; drive usage; folders; summary |
| Setup | `screens/wizard.js` | 3 steps; shown while no drive or no folders |
| Preview | `screens/preview.js` | dry run before each backup |
| Contents | `screens/contents.js` | browse, preview, versions, restore |
| History | `screens/history.js` | runs and logs |
| Compare folders | `screens/compare.js` | compare a source (master) folder with a destination; read-only (`core/comparer.py`, `/api/compare*`, its own job lane) |
| Settings | `screens/settings.js` | folders, drive, computer name, exclusions, verification, **About** |

Icons: the font `vendor/fonts/material-symbols-subset.woff2` contains **only the icons already used**. Reuse an
existing name (`grep -oh 'icon("[a-z_]*"' ui -r`) or regenerate the subset with the new ligature added; an
unknown name renders as its text.

Help: `help/user-manual.html` is a self-contained page (own CSS, light/dark, print styles), shown in an
`<iframe>` inside a modal (CSP allows `frame-src 'self'`) and openable in the browser via `/api/help/open`.

---

## 7. Configuration and tuning knobs

| Constant | Default | File | Effect |
|---|---|---|---|
| `CHUNK_SIZE` | 1 MB | core/config.py | read/write/hash block size |
| `SPACE_HEADROOM` | 64 MB | core/config.py | free space kept beyond the bytes to copy |
| `DEFAULT_EXCLUSIONS` | caches, Trash, `node_modules`, temp files… | core/config.py | applied to new settings |
| `RESUME_MIN_SIZE` | 32 MB | core/copier.py | files at least this big resume part-way |
| `RESUME_CHECKPOINT` | 64 MB | core/copier.py | bytes between fsync'd checkpoints (smaller = less re-copy, more fsyncs) |
| `COMMIT_EVERY_FILES` / `_SECONDS` | 100 / 2 s | core/runner.py | manifest commit frequency |
| `EMIT_INTERVAL` | 0.1 s | core/runner.py | progress event throttle |
| `MTIME_TOLERANCE_NS` | 2 s | runner.py, verifier.py | date tolerance for FAT-family drives |
| `HEARTBEAT_SECONDS` | 5 s | core/status.py | status-file write interval during a run |
| `STALE_SECONDS` | 60 s | core/status.py | no heartbeat for this long = interrupted |
| `QUIT_JOB_WAIT_SECONDS` | 30 s | server/app.py | Exit waits this long for a stopped job |
| poll interval | 5 s idle, 15 s busy | ui/app.js | how fast a plugged-in drive is noticed |
| `version` / `__version__` | 1.2.1 | pyproject.toml, smartbackup/__init__.py | keep both in step |
| `DEVELOPER` | Claudification by Muni | smartbackup/__init__.py | shown in About |

Per-computer settings live in `~/Library/Application Support/SmartBackup/settings.json` (Mac) or
`%APPDATA%\SmartBackup\settings.json` (Windows); override with the `SMARTBACKUP_SETTINGS` environment variable.
Fields: `destination`, `backup_id`, `computer_name` (pinned on first save), `sources`, `exclusions`,
`verify_mode`, `version_retention` (`all`), `next_source_id`, `last_verify`.

---

## 8. Cross-platform details

- **OS layer**: add anything OS-specific to both `core/system/macos.py` and `windows.py` and export it from
  `core/system/__init__.py`; the rest of the code imports only from there.
- **File names**: characters exFAT/Windows reject (`: * ? " < > | \`, control characters, trailing space/dot)
  are stored as Unicode private-use look-alikes (the SMB "SFM" mapping) by `core/names.py`; the manifest keeps the
  real name, and restore decodes it.
- **Case**: on case-insensitive drives two names differing only by case (or Unicode normalisation) cannot coexist;
  the second is marked failed with an explanation (`find_collisions`).
- **Cloud placeholders**: iCloud "dataless" files and `.icloud` stubs (Mac) and OneDrive recall-on-access files
  (Windows) are skipped, never downloaded.
- **Symlinks** are recorded and skipped, never followed.
- **ctime**: on macOS it is the inode change time (moves on edits, renames, permission and xattr changes, which is
  why a ctime-only change is checked rather than copied); on Windows it is the creation time, so it never triggers checks.
- **Privacy (macOS TCC)**: permission errors are recognised (`is_privacy_error`) and reported with a Full Disk Access hint.

---

## 9. Building, running and testing

```bash
# development
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m smartbackup.main              # app window (or browser)
.venv/bin/python -m smartbackup.main --no-window  # serve only; prints the URL with the token
.venv/bin/smartbackup --help                      # command line

# tests (a few seconds)
.venv/bin/python -m pytest -q

# packages
./packaging/macos/build_macos.sh                  # dist/Smart Backup Manager.app + dist/SmartBackupManager-mac.dmg
powershell -File packaging\windows\build_windows.ps1   # on Windows: dist\SmartBackupManager\SmartBackupManager.exe
```

The UI folder (including `help/`) is bundled with `--add-data`, so new UI files need no packaging change.

**Windows build on GitHub** (`.github/workflows/windows-build.yml`). Publishing a GitHub release starts it on
`windows-latest`; you can also run it by hand from *Actions > Windows build > Run workflow* with a tag (empty: a test
build, kept with the run only), and optionally a *ref* to build instead of the tag, such as `main`, whose version must match). It:
1. Checks out the tag and runs the whole test suite on Windows with Python 3.12.
2. Builds with `build_windows.ps1` (reusing a `.venv-win` it creates first).
3. Starts the `.exe` with `--no-window --insecure-no-token` and checks that `/api/about` reports the tag's version.
4. Attaches `SmartBackupManager-<version>-windows.zip` to the release (`gh release upload --clobber`).

It cannot click through the window, so open the `.exe` on a real PC once per release.

Test files: `test_units.py` (scanner, differ, copier, manifest), `test_scenarios.py` (full runs with fault injection:
cancel, unplug, disk full, crash, changing files), `test_api.py` (HTTP flow), `test_cross_platform.py` (names,
two computers, migration, Windows helpers), `test_resume.py` (part-way resume, lost records, ctime checks,
drive identity), `test_status_file.py` (status file and plug-in check), `test_app_meta.py` (About, Exit),
`test_compare.py` (comparison engine, folder rollup, API, folder picker), `test_sync.py` (Copy / Merge plans,
both directions, safety folder, API).
Fixtures in `conftest.py` give a `src` folder, a `dest` "drive" and a fixed computer name `TestMac`.

---

## 10. Recipes for common changes

- **Add an exclusion by default** → `DEFAULT_EXCLUSIONS` (existing users keep their saved list; they can add it in Settings).
- **Change how often a large copy checkpoints** → `RESUME_CHECKPOINT` / `RESUME_MIN_SIZE`.
- **Add a field to the status file** → set it in `StatusWriter.begin/update/finish`; readers ignore unknown fields.
  Bump `status.FORMAT` only for incompatible changes.
- **Add an API endpoint** → in `create_app()`; raise the `errors.py` types for automatic status codes
  (`BackupError` 400, `DriveUnavailable`/`JobBusy`/`InsufficientSpace` 409, `KeyError`/`FileNotFoundError` 404).
  Long work goes through `jobs.start(kind, work)` and publishes events on `bus`.
- **Add a screen** → `ui/screens/<name>.js` with `mount(root)`, register it in `ROUTES` in `app.js`, add a nav link in `index.html`.
- **Add a dashboard button** → `renderHead()` in `dashboard.js`; shared actions belong in `app.js`.
- **Change the version** → `pyproject.toml` `version` and `smartbackup/__init__.py` `__version__`; also the first
  line of this document and of the user manual.
- **Automatic backup on plug-in** (not built, by decision) → would hook into `get_state`/`resolve_drive` noticing a
  transition to connected and call the same path as `POST /api/runs`.

---

## 11. Known limitations

- Every run rescans all source folders (stat only, about 40,000 files/s with a warm cache). A threaded scan was
  measured and was slower; a future speed-up would use macOS FSEvents / Windows USN journal.
- Old versions are kept forever (`version_retention = "all"`); there is no pruning yet.
- The backup is not encrypted.
- Re-hashing a resumed partial reads its prefix back from the drive once (hash state cannot be saved).
- **Change time on Windows** (since 1.2.1). `st_ctime` is the *creation* time on Windows, so
  `system.change_time_ns()` reads the NTFS change time instead (`GetFileInformationByHandleEx`, one handle per file
  while scanning).
  - It is stored **negated**, so the differ can tell it from creation times recorded by earlier versions. Those
    are refreshed on the first run (`ctime_fill`), not treated as edits.
  - It is `0` (unknown, check skipped) on FAT/exFAT sources, which keep no change time.
  - Mac-only tests skip on Windows: names with `? : " |`, iCloud placeholders, chmod-unreadable folders, and an
    unplug simulated by renaming the drive folder. Everything else passes on Windows in the GitHub build.
- Compare folders keeps its results in memory (one entry per file); very large trees (millions of files) use a
  lot of memory. Results are lost when the app closes; save the report to keep them.
- Copy / Merge never deletes, so it cannot make an exact mirror (files only in the target stay).
- Only one app instance should use a drive at a time; the status heartbeat (60 s) prevents the UI from calling a
  backup run by the command line "interrupted" while it is active.
