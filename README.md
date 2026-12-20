# Smart Backup Manager

Version 1.2.1 · Developed and owned by Claudification by Muni

- **User manual:** [smartbackup/ui/help/user-manual.html](smartbackup/ui/help/user-manual.html) (also the **Help** button on the Dashboard)
- **Technical documentation for developers:** [TECHNICAL.md](TECHNICAL.md)

Incremental backups from Mac and Windows computers to one external drive, formatted exFAT so both
systems can read it. The design and its decisions are in the
[design plan](https://claude.ai/artifact/DnobaEAehKGLUqwC9W3fVc) (section 17).

Status: the backend (milestones 1 to 4) and the UI (milestones 5 and 6) are built and tested on macOS.
Packaging scripts exist for both systems; the Windows build has not yet been run on a real Windows PC.

## The app

`smartbackup-app` (or `python -m smartbackup.main`) opens a native window: WebKit on macOS, Edge WebView2 on Windows.
The screens are plain HTML, CSS and JavaScript modules in `smartbackup/ui/`, with no build step and no network access:

- **Setup**: three steps (folders, drive, review), then a preview of the first backup.
- **Dashboard**: status, backup job, live progress with speed and time left, drive usage by folder, per-folder table, safe eject.
- **Contents**: browse every computer's backup; view images, video, audio, PDF and text; choose an older version; restore or save a copy.
- **History**: every run, with its log (errors-only filter).
- **Settings**: folders, drive, computer name, exclusions, verification.
- **Compare folders** (Dashboard > *Compare TWO Folders*): compare a source folder (master copy) with a destination,
  file by file and folder by folder (SHA-256 or size and date), with a summary, filters and a CSV/TXT report.
  **Copy / Merge** then copies missing and/or incomplete files either way. Nothing is ever deleted, and replaced
  files are kept in `.compare-replaced/<date time>/`.

`python -m smartbackup.main --no-window` serves the same UI in a browser at the printed URL (which carries the access token).

## What's new

- **1.2.1**: Windows now notices files whose contents were edited while their modified date was put back. It
  reads the NTFS change time; earlier versions read the creation time, which never moves. Existing Windows
  backups upgrade without re-reading their files.
  - **Fixed:** the Windows program closed straight away when opened, because a program with no console has no
    output streams. Its output now goes to `%APPDATA%\SmartBackup\app-output.log`.
  - The Windows program is now built and tested on GitHub for each release.
- **1.2**: Copy / Merge after a comparison. Choose the direction (Source → Destination or Destination → Source)
  and what to copy (only missing files, only incomplete files, or merge all). A preview warns about files that
  would be replaced by an older or smaller version. The folders are compared again automatically afterwards.
- **1.1**: Compare two folders. Browse… buttons (and Add folder) now open the native Finder / File Explorer
  dialog.
- **1.0**: first release.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest            # SBM_LARGE=1 also runs the 100,000-file test
```

## Mac and Windows

Release builds:
- **Mac:** `./packaging/macos/build_macos.sh` builds the `.dmg`.
- **Windows:** GitHub builds it. Publishing a release runs `.github/workflows/windows-build.yml`, which tests and
  builds on Windows and attaches `SmartBackupManager-<version>-windows.zip` to the release.

Everything that differs between the two systems is in two files:

- [smartbackup/core/system/macos.py](smartbackup/core/system/macos.py): drives under /Volumes, Finder, `diskutil eject`, iCloud online-only files
- [smartbackup/core/system/windows.py](smartbackup/core/system/windows.py): drive letters, File Explorer, eject, OneDrive online-only files

Build the app on each system with its own script:

```sh
./packaging/macos/build_macos.sh          # on a Mac   -> dist/Smart Backup Manager.app + dist/SmartBackupManager-mac.dmg
.\packaging\windows\build_windows.ps1      # on Windows -> dist\SmartBackupManager\SmartBackupManager.exe
```

The Mac build runs on the kind of chip it was built on (Apple Silicon here) and needs macOS 14 or newer.
It is not signed with an Apple Developer ID, so the first time on another Mac use
System Settings > Privacy & Security > Open Anyway.

## Command line

```sh
smartbackup preview --dest /Volumes/MyDrive ~/Documents ~/Pictures   # dry run
smartbackup backup  --dest /Volumes/MyDrive ~/Documents ~/Pictures   # Ctrl-C cancels; next run resumes
smartbackup status  --dest /Volumes/MyDrive   # where the latest backup stands (backup-status.json)
smartbackup history --dest /Volumes/MyDrive
smartbackup log     --dest /Volumes/MyDrive 2
smartbackup verify  --dest /Volumes/MyDrive [--full]
smartbackup browse  --dest /Volumes/MyDrive [--source-id 1 --path sub/folder]
smartbackup restore --dest /Volumes/MyDrive --source-id 1 [--path sub/file.txt] [--version 2026-12-07_183000] --to ~/Restored
smartbackup drives
```

Exit codes: 0 ok, 1 failed, 2 not enough space (preview), 3 finished with some files not copied, 130 cancelled.

## Service

```sh
smartbackup-app --no-window     # prints http://127.0.0.1:<port>/?token=...
```

Every `/api/` request needs the token, sent as the `X-SBM-Token` header or as a `?token=` query parameter
(a browser `EventSource` cannot set headers). The server only listens on 127.0.0.1.

| Method | Route | Purpose |
| --- | --- | --- |
| GET | /api/state | Drive status, sources, backup totals, last run, current job |
| GET | /api/drives | Mounted external volumes |
| GET, PUT | /api/settings | Destination, exclusions, verify mode |
| POST | /api/sources | Add a source folder `{"path": ...}` |
| DELETE | /api/sources/{id} | Remove a source (its backup is kept) |
| POST | /api/preview | Scan and diff, return counts without copying |
| POST | /api/runs | Start a backup run (202, returns `run_id`) |
| POST | /api/runs/{id}/cancel | Cancel the running backup |
| GET | /api/runs | Run history for this computer (`?all_computers=true` for all) |
| GET | /api/runs/{id}/log | Log text for one run |
| GET | /api/events | Server-Sent Events progress stream |
| POST | /api/verify | Start verification `{"mode": "quick" or "full"}` |
| GET | /api/browse | Sources, or `?source_id=&path=` folder listing with versions |
| POST | /api/restore | `{"items": [{"source_id", "path", "version"}], "target", "overwrite"}` |
| GET | /api/failures | Files this computer could not copy, with the reason |
| POST | /api/reveal | Show a backed-up file in Finder / File Explorer |
| POST | /api/drives/eject | Safely eject the destination drive |
| GET | /api/about | Name, version, developer and owner |
| POST | /api/help/open | Open the user manual in the default browser |
| POST | /api/app/quit | Exit the app; `{"stop_job": true}` stops a running job safely first |
| GET | /api/jobs/current | Current and last job |
| POST | /api/jobs/current/cancel | Cancel whatever job is running |
| POST | /api/pick-folder | Open the app window's native folder dialog `{"start"}`; `available: false` in a browser |
| POST | /api/compare | Compare two folders `{"source", "destination", "mode": "full" or "quick", "ignore_system"}` (202) |
| GET | /api/compare | Running comparison or copy, last summary, last copy result |
| GET | /api/compare/folders | Per-folder results `?status=&q=&folder=&offset=&limit=` |
| GET | /api/compare/files | Per-file results, same filters (`status=problems` for everything that differs) |
| POST | /api/compare/export | Save the report (.csv + .txt) to Downloads and show it |
| POST | /api/compare/sync/preview | What Copy / Merge would do `{"direction": "to_destination" or "to_source", "scope": "missing", "incomplete" or "all"}` |
| POST | /api/compare/sync | Start Copy / Merge (202), same body |
| POST | /api/compare/cancel | Stop the running comparison or copy |

Only one job (backup, verify, restore, or preview) runs at a time; others get 409. Comparisons and copies run in
a separate lane (one at a time there too), so they never block a backup.

## Layout on the drive

```
/Volumes/MyDrive/SmartBackup/            (E:\SmartBackup\ on Windows)
  backup-status.json                     where the latest backup of each computer stands (readable JSON)
  data/<Computer>/<source folder>/...    mirror of each source, one folder per computer
  .sbm/manifest.db                       SQLite manifest shared by all computers
  .sbm/versions/<run time>/<Computer>/...  previous copies of modified files (all kept)
  .sbm/logs/run-0001.log                 one log per run, plus verify-*.log
  .sbm/config.json                       sources and exclusions per computer
  .sbm/backup-id.json                    this backup's id: the app finds the drive by it, whatever it is mounted as
```

### Resuming an interrupted backup

- `backup-status.json` is rewritten when a backup starts, every 5 seconds while it runs (progress,
  current file, files and bytes left), and when it ends. If the drive is unplugged mid-backup it keeps
  saying `running`. When the drive is plugged in again, the app sees the heartbeat is over 60 s old,
  rewrites it as `interrupted`, and the dashboard offers **Resume backup**. `smartbackup status --dest …`
  prints it. The file is a summary; the counts the app shows come from the manifest.
- Every file to copy is marked `pending` in the manifest before copying starts, and `backed_up` once
  its copy is complete. The next run copies what is still `pending` or `failed` and skips the rest.
- Files of 32 MB and more are checkpointed every 64 MB (`.<hash>.sbm-tmp` plus `.<hash>-part.sbm-tmp`
  next to the copy). After a cancel, unplug or crash, the copy carries on from the last checkpoint.
- If a copy reached the drive but its manifest update was lost, the next run sees the finished copy
  (same size and date), hashes it, and records it without copying again or making an "old version".
- A changed file whose new contents equal the backed-up copy (only its date moved) is not versioned.
- Besides size and modified time, each file's change time (ctime) is recorded. If only the change time
  moved, the file is read and compared with the recorded hash: copied if different, else just noted.

File names that exFAT or Windows reject (`: * ? " < > | \`, a trailing space or dot) are stored with
Unicode look-alike characters; the manifest keeps the real names and restore puts them back.
