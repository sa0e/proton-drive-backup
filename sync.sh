#!/usr/bin/env bash
# Push a local file or folder to Proton Drive using the official proton-drive CLI.
#
# Push only: new files are uploaded, changed files get a new revision (Proton keeps
# the history), unchanged files are skipped. Nothing is ever deleted remotely.
#
# Usage: sync.sh [-v] [LOCAL_PATH] [REMOTE_PARENT]
#
# LOCAL_PATH is uploaded *into* REMOTE_PARENT under its own name:
#   sync.sh ~/Documents /my-files/Backups   ->   /my-files/Backups/Documents
set -euo pipefail

# Used when an argument is left out. Edit to taste.
DEFAULT_LOCAL="$HOME/Documents"
DEFAULT_REMOTE="/my-files/Backups"

PD=proton-drive

usage() {
    cat <<EOF
Usage: $(basename "$0") [-v] [LOCAL_PATH] [REMOTE_PARENT]

Uploads LOCAL_PATH into REMOTE_PARENT on Proton Drive, under its own name
(e.g. ~/Documents + /my-files/Backups -> /my-files/Backups/Documents).
New files are uploaded, changed files get a new revision, nothing is deleted.

  LOCAL_PATH      default: $DEFAULT_LOCAL
  REMOTE_PARENT   default: $DEFAULT_REMOTE (must be under /my-files)
  -v, --verbose   verbose CLI output
  -h, --help      show this help
EOF
}

die() { echo "error: $*" >&2; exit 1; }
log() { echo "[$(date '+%F %T')] $*"; }

verbose=()
args=()
for a in "$@"; do
    case "$a" in
        -h|--help) usage; exit 0 ;;
        -v|--verbose) verbose=(-v) ;;
        -*) usage >&2; die "unknown option: $a" ;;
        *) args+=("$a") ;;
    esac
done
(( ${#args[@]} <= 2 )) || { usage >&2; die "too many arguments"; }

command -v "$PD" >/dev/null || die "'$PD' not found (install proton-drive-cli)"

local_path="${args[0]:-$DEFAULT_LOCAL}"
remote_parent="${args[1]:-$DEFAULT_REMOTE}"

[[ -e "$local_path" ]] || die "local path does not exist: $local_path"
local_path="$(realpath -- "$local_path")"

remote_parent="${remote_parent%/}"
[[ "$remote_parent" == /my-files || "$remote_parent" == /my-files/* ]] \
    || die "remote parent must be /my-files or a folder under it, got: $remote_parent"

# One run at a time.
lock="${XDG_RUNTIME_DIR:-/tmp}/proton-drive-sync.lock"
exec 9>"$lock"
flock -n 9 || die "another sync is already running (lock: $lock)"

"$PD" fs info /my-files >/dev/null 2>&1 \
    || die "not logged in to Proton Drive; run: $PD auth login"

# Create any missing folders in remote_parent.
current=/my-files
IFS=/ read -r -a parts <<< "${remote_parent#/my-files}"
for name in "${parts[@]}"; do
    [[ -n "$name" ]] || continue
    if ! "$PD" fs info "$current/$name" >/dev/null 2>&1; then
        log "creating remote folder $current/$name"
        "$PD" fs create-folder "$current" "$name" >/dev/null
    fi
    current="$current/$name"
done

start=$SECONDS
log "syncing $local_path -> $remote_parent/$(basename "$local_path")"
status=0
"$PD" "${verbose[@]}" fs upload \
    -f create-new-revision -d merge -t \
    "$local_path" "$remote_parent" || status=$?

elapsed=$((SECONDS - start))
if (( status == 0 )); then
    log "done in ${elapsed}s"
else
    log "upload failed (exit $status) after ${elapsed}s"
fi
exit "$status"
