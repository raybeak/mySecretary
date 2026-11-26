#!/usr/bin/env bash
set -euo pipefail

# Automated GPG-encrypted SQLite WAL backup (1-Month Rocky 8.10 lease safeguard).
# Runs sqlite3 .backup into RAM (/dev/shm), verifies PRAGMA integrity_check,
# encrypts to GPG recipients, prunes old snapshots, and optionally mirrors via rsync.

DB_PATH="${1:-$HOME/.local/share/mySecretary/data/secretary.db}"
BACKUP_DIR="${2:-$HOME/.local/share/mySecretary/backups}"
RECIPS_FILE="${GPG_RECIPIENTS_FILE:-$HOME/.config/myos/gpg-recipients}"
KEEP_COUNT="${BACKUP_KEEP_COUNT:-14}"
MIRROR_TARGET="${BACKUP_MIRROR_TARGET:-}"
DRY_RUN="${DRY_RUN:-0}"

if [[ ! -f "$DB_PATH" ]]; then
    echo "backupDb: DB not found at $DB_PATH (nothing to back up)" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

umask 077
SHM_DIR="${SHM_DIR:-/dev/shm}"
if [[ ! -d "$SHM_DIR" ]]; then
    echo "backupDb: $SHM_DIR unavailable; refusing disk staging" >&2
    exit 1
fi

TMP_SNAP="$SHM_DIR/.mysec_backup_$$.db"
cleanup() {
    if [[ -e "$TMP_SNAP" ]]; then
        shred -u "$TMP_SNAP" 2>/dev/null || rm -f "$TMP_SNAP"
    fi
}
trap cleanup EXIT

PY_BIN="$(command -v python3.12 || command -v python3)"
"$PY_BIN" - "$DB_PATH" "$TMP_SNAP" <<'PY'
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(src_path)
dst = sqlite3.connect(dst_path)
try:
    src.backup(dst)
    row = dst.execute("PRAGMA integrity_check;").fetchone()
    if not row or row[0] != "ok":
        print(f"backupDb: integrity_check failed: {row}", file=sys.stderr)
        sys.exit(1)
finally:
    dst.close()
    src.close()
PY
chmod 600 "$TMP_SNAP"
INTEGRITY="ok"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="$BACKUP_DIR/secretary_${STAMP}.db.gpg"

if [[ "$DRY_RUN" == "1" ]]; then
    echo "DRY_RUN_OK integrity=$INTEGRITY target=$OUT_FILE"
    exit 0
fi

if [[ ! -s "$RECIPS_FILE" ]]; then
    echo "backupDb: GPG recipients file missing or empty: $RECIPS_FILE" >&2
    exit 1
fi

GPG_ARGS=()
while IFS= read -r line; do
    line="${line%%#*}"
    line="${line// /}"
    [[ -z "$line" ]] && continue
    GPG_ARGS+=(-r "$line")
done < "$RECIPS_FILE"

if (( ${#GPG_ARGS[@]} == 0 )); then
    echo "backupDb: no recipients parsed from $RECIPS_FILE" >&2
    exit 1
fi

gpg --batch --yes --trust-model always --encrypt --armor "${GPG_ARGS[@]}" -o "$OUT_FILE" "$TMP_SNAP"
chmod 600 "$OUT_FILE"
echo "backupDb: created $OUT_FILE"

# Prune backups older than KEEP_COUNT
mapfile -t ALL_BACKUPS < <(ls -1t "$BACKUP_DIR"/secretary_*.db.gpg 2>/dev/null || true)
if (( ${#ALL_BACKUPS[@]} > KEEP_COUNT )); then
    for old in "${ALL_BACKUPS[@]:KEEP_COUNT}"; do
        rm -f "$old"
    done
fi

if [[ -n "$MIRROR_TARGET" ]]; then
    rsync -az "$OUT_FILE" "$MIRROR_TARGET"
    echo "backupDb: mirrored to $MIRROR_TARGET"
fi
