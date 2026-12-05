# free-up-space-macos task runner
#
# Run `just` (no args) or `just --list` to see every recipe with its
# doc-comment. All log recipes operate on free-up-space-macos.log.jsonl
# in this directory, written by ActionLogger in free-up-space-macos.py.
#
# Dependencies: just, jq, and Python 3 with requirements.txt installed.
# Recipe parameters are passed as positional arguments, never shell source.
set positional-arguments

log_file := "free-up-space-macos.log.jsonl"

# Default: list every recipe with its doc-comment.
default:
    @just --list --unsorted

# List every recipe (same as running `just` with no args).
help:
    @just --list --unsorted

# ---------------------------------------------------------------------------
# Log viewing
# ---------------------------------------------------------------------------

# Pretty-print the last 50 log records.
log:
    @tail -50 {{log_file}} | jq .

# Follow the log live (Ctrl-C to exit).
log-tail:
    @tail -F {{log_file}} | jq -c .

# Every failure across all sessions.
log-fail:
    @jq -c 'select(.result == "failure")' {{log_file}}

# Every successful Time Machine restore.
log-restores:
    @jq -c 'select(.action == "restore_app_from_tm" and .result == "success") | {ts, app: .details.app, source: .details.source, dest: .details.dest}' {{log_file}}

# Every app move to an external volume.
log-moves:
    @jq -c 'select(.action == "move_app_to_volume") | {ts, result, app: .details.app, dest: .details.dest, size_gb: .details.size_gb}' {{log_file}}

# Distinct session ids, newest last.
log-sessions:
    @jq -r '.session' {{log_file}} | sort -u

# Most recent session id only.
log-latest-session:
    @jq -r '.session' {{log_file}} | tail -1

# Records mentioning the given app (case-insensitive). Usage: just log-app FreeCAD
log-app name:
    @jq -c --arg q "$1" 'select(((.details.app // "") | ascii_downcase) | contains($q | ascii_downcase))' {{log_file}}

# All records for one session id. Usage: just log-session 20260515T203011Z
log-session id:
    @jq -c --arg s "$1" 'select(.session == $s)' {{log_file}}

# Summary counts: action × result.
log-stats:
    @jq -r '"\(.action)\t\(.result)"' {{log_file}} | sort | uniq -c | sort -rn

# Rotate the current log to a timestamped .bak file (does NOT delete).
log-rotate:
    @if [ -f {{log_file}} ]; then \
        rotated="{{log_file}}.$(date +%Y%m%d-%H%M%S).bak"; \
        mv "{{log_file}}" "$rotated" && echo "Rotated to $rotated"; \
    else \
        echo "No log file to rotate"; \
    fi

# ---------------------------------------------------------------------------
# Common script invocations
# ---------------------------------------------------------------------------

# Restore every uncommented app listed in apps-to-restore.txt from Time Machine.
restore-from-file:
    sudo python3 free-up-space-macos.py --restore-app-file apps-to-restore.txt

# Restore one specific app from the latest Time Machine backup containing it.
# Usage: just restore-app "Google Chrome"
restore-app name:
    sudo python3 free-up-space-macos.py --restore-app "$1"

# Print Time Machine status (drive, last backup time, etc.).
tm-status:
    sudo python3 free-up-space-macos.py --check-tm-status
