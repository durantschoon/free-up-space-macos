# TODO

## Parked — 2026-12-06

The user has put this repository on ice. Resume from this checklist when work
restarts; live validation is still outstanding.

### Saved state

- [x] Committed and pushed the restore/logging cleanup to `main` in `25f5064`
  (`Add safe Time Machine app restores and action logging`).
- [x] Added named and batch Time Machine restores, action logs, and `just` tasks.
- [x] Restore into a staging directory before replacing an existing app; attempt
  rollback if installation fails and preserve the original if rollback fails.
- [x] Reject path inputs and symlink destinations; preserve confirmation prompts
  in restore shortcuts and pass task arguments literally to the shell.
- [x] Added a tracked `apps-to-restore.example.txt`. The personal
  `apps-to-restore.txt`, action logs, rotated logs, and `logs/` stay local and
  ignored. They will not arrive with a fresh clone.
- [x] Passed 17 automated tests in `tests/test_tm_restore.py`, CLI help, task
  argument/confirmation checks, and Git whitespace checks on 2026-12-05.
  Tests used temporary directories and mocked Time Machine commands; they did
  not restore or delete real apps.

### Resume checklist — do these before trusting live restores

- [ ] Recreate the Python environment and rerun the automated tests. The previous
  test environment was under `/tmp`; do not depend on it still existing.
  The system Python lacked `rich` during the cleanup. A local environment can
  be prepared and checked with:

  ```sh
  uv venv
  uv pip install rich
  .venv/bin/python tests/test_tm_restore.py
  ```

  `requirements.txt` remains the source of truth for dependencies; review it if
  it has changed since this checklist was written.
- [ ] Connect the Time Machine drive and run the script's read-only
  `--check-tm-status` mode. Use sudo with the explicit `.venv/bin/python`
  interpreter if the default Python lacks dependencies. The `just` restore
  and status tasks use `sudo python3`, which may select a different interpreter.
  Resolve backup access or terminal Full Disk Access problems before continuing.
- [ ] Choose one small, nonessential app present in a retained backup. Quit it,
  keep a separate recoverable copy, and allow enough free space for a restored
  copy alongside the existing app. Do not start with the personal batch list.
- [ ] Run the named-app restore mode (`--restore-app`) and decline replacement.
  Confirm the existing app is untouched and still opens.
- [ ] Quit the app again, repeat the restore, and approve replacement. Confirm
  the selected backup path, successful installation, and absence of staging
  cleanup warnings. Launch the restored app and perform a basic task.
- [ ] Check that app's recent records with `just log-restores` and
  `just log-fail`; distinguish older failures by timestamp. Investigate any
  preserved staging directory before removing it.
- [ ] Separately validate restoring an app that is absent from `/Applications`,
  then a small batch containing comments and blank lines. Preserve a recovery
  copy when arranging the absent-app test.
- [ ] Record the macOS version, backup layout, tested apps, date, and outcomes
  here. Update README testing notes only after observed results. No live
  validation result was reported before the repository was parked.

### Remaining limits

- A successful restore command and an app directory do not establish that the
  app is intact or launches; live checks above are still required.
- Replacement uses multiple renames and is not atomic across power loss.
- Mocked tests cover restoration failures, interrupted installation, and failed
  rollback. Do not induce failures against important installed apps merely to
  repeat those tests.
- Existing backup searches cover a fixed set of volume directory names; verify
  the actual backup layout if an app cannot be found.
- Earlier logs show Time Machine status checks and deletions in June 2026, but
  they do not validate the staged restore implementation added in December.

## High Priority

- [x] **Time Machine Integration** - COMPLETED (October 2025)
  - ✅ Time Machine is now the PRIMARY strategy
  - ✅ Automatically detects TM backups
  - ✅ Guides user to verify apps exist in TM
  - ✅ Deletes apps the user has verified in a backup, without copying them
  - ✅ Falls back to external drive if TM unavailable
  - ✅ Restoration guidance through the Time Machine GUI
  - **⚠️ PENDING TESTING**: Will be tested when next macOS upgrade requires disk space

- [ ] **Test Time Machine Integration** - When next macOS upgrade occurs
  - Real-world validation of TM detection
  - Verify app verification workflow
  - Test deletion and restoration
  - Fix any bugs discovered

- [ ] **Detect Corrupted Copies** (External drive method only)
  - Current issue: Multiple manual copy attempts may result in smaller file sizes on external disk
  - Potential solutions:
    - Compare file counts between source and destination
    - Verify critical files (executables, Info.plist, frameworks)
    - Hash comparison for key files
    - Deep integrity checking
  - Time Machine avoids this manual-copy workflow, but restored apps still need validation.

- [ ] **Fix/prevent missing icons for restored apps**
  - When applications are moved or restored on macOS, the system icon cache may not update properly, causing apps to appear with generic icons
  - Potential solutions to investigate:
    - Force icon cache refresh using `touch` or similar commands
    - Use macOS's icon services commands (`iconutil`, Launch Services)
    - Set proper extended attributes (xattr) that macOS uses for icon display
    - Rebuild the Launch Services database (`lsregister`)

## Medium Priority

- [ ] Improve automated move success rate for external drive method (investigating alternatives to `shutil.move`)
- [ ] Add size verification after copies complete (external drive method)
- [ ] Better handling of apps with SIP/system protection (external drive method)
- [ ] Dry-run mode to preview actions without making changes
- [ ] Add example workflow screenshots to README

Note: Time Machine method has largely eliminated the need for many of these improvements!

## Low Priority

- [ ] Support for moving other large directories (not just apps)
- [ ] Compression options for rarely-used apps
