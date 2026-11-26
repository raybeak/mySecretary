#!/usr/bin/env bash
set -euo pipefail

# 1-Command Laptop -> Rocky 8.10 / Oracle A1 Cloud Hub cutover (COA 5C).
# Encrypts SQLite WAL snapshot in /dev/shm, transfers over SSH/Tailscale, builds
# multi-arch Containerfile via rootless Podman, and leaves Laptop in spoke-only mode.

DRY_RUN=0
if [[ "${1:-}" == "--dry-run" ]]; then
    DRY_RUN=1
    shift
fi

SSH_TARGET="${1:-}"
if [[ -z "$SSH_TARGET" ]]; then
    echo "Usage: $0 [--dry-run] <user@vm-host>" >&2
    exit 2
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LOCAL_DB="${LOCAL_DB:-$REPO_DIR/data/secretary.db}"
ENV_GPG="${ENV_GPG:-$HOME/workspace/.env.gpg}"
AGENTS_MD="${AGENTS_MD:-$HOME/AGENTS.md}"
RECIPS_FILE="${GPG_RECIPIENTS_FILE:-$HOME/.config/myos/gpg-recipients}"

if [[ "$DRY_RUN" == "1" ]]; then
    echo "DRY_RUN migrateHub repo=$REPO_DIR target=$SSH_TARGET"
    echo "STEP1: stop local mySecretaryHub.service if active"
    echo "STEP2: snapshot $LOCAL_DB in /dev/shm -> integrity_check -> gpg encrypt"
    echo "STEP3: rsync sanitized repo (excluding .git/.venv/data/.env*/*token*.json) to $SSH_TARGET"
    echo "STEP4: transfer $ENV_GPG + $AGENTS_MD + encrypted DB snapshot over SSH"
    echo "STEP5: remote podman build -f ops/Containerfile -t localhost/mysecretary-hub:latest ."
    echo "STEP6: remote decrypt DB (0600) + enable mySecretaryHubPodman.service & mySecretaryBackup.timer"
    echo "STEP7: Laptop switches to spoke-only mode (mySecretarySpoke.service)"
    exit 0
fi

if [[ ! -f "$ENV_GPG" ]]; then
    echo "migrateHub: encrypted secrets not found at $ENV_GPG" >&2
    exit 1
fi

systemctl --user stop mySecretaryHub.service 2>/dev/null || true

umask 077
TMP_DIR="/dev/shm/.mysec_mig_$$"
mkdir -p "$TMP_DIR"
chmod 700 "$TMP_DIR"
cleanup() {
    if [[ -d "$TMP_DIR" ]]; then
        find "$TMP_DIR" -type f -exec shred -u {} + 2>/dev/null || true
        rm -rf "$TMP_DIR"
    fi
}
trap cleanup EXIT

HAS_DB=0
if [[ -f "$LOCAL_DB" ]]; then
    HAS_DB=1
    python3 - "$LOCAL_DB" "$TMP_DIR/secretary.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
try:
    src.backup(dst)
    row = dst.execute("PRAGMA integrity_check;").fetchone()
    if not row or row[0] != "ok":
        print(f"migrateHub: local DB integrity_check failed: {row}", file=sys.stderr)
        sys.exit(1)
finally:
    dst.close()
    src.close()
PY

    GPG_ARGS=()
    while IFS= read -r line; do
        line="${line%%#*}"
        line="${line// /}"
        [[ -z "$line" ]] && continue
        GPG_ARGS+=(-r "$line")
    done < "$RECIPS_FILE"
    gpg --yes --encrypt --armor "${GPG_ARGS[@]}" -o "$TMP_DIR/secretary.db.gpg" "$TMP_DIR/secretary.db"
    shred -u "$TMP_DIR/secretary.db"
fi

rsync -az --delete \
    --exclude='.git/' \
    --exclude='.venv/' \
    --exclude='data/' \
    --exclude='.env' \
    --exclude='.env.*' \
    --exclude='*token*.json' \
    --exclude='__pycache__/' \
    --exclude='.pytest_cache/' \
    "$REPO_DIR/" "$SSH_TARGET:~/.local/share/mySecretary/app/"

scp -p "$ENV_GPG" "$SSH_TARGET:~/.local/share/mySecretary/config/.env.gpg"
if [[ -f "$AGENTS_MD" ]]; then
    scp -p "$AGENTS_MD" "$SSH_TARGET:~/.local/share/mySecretary/config/AGENTS.md"
fi
if [[ "$HAS_DB" == "1" ]]; then
    scp -p "$TMP_DIR/secretary.db.gpg" "$SSH_TARGET:~/.local/share/mySecretary/backups/migrate_seed.db.gpg"
fi

ssh "$SSH_TARGET" "HAS_DB=$HAS_DB bash -euo pipefail -s" <<'REMOTE'
BASE="$HOME/.local/share/mySecretary"
chmod 600 "$BASE/config/.env.gpg"
chmod +x "$BASE/app/ops/deploy/backupDb.sh"

cd "$BASE/app"
podman build -f ops/Containerfile -t localhost/mysecretary-hub:latest .

if [[ "$HAS_DB" == "1" ]]; then
    umask 077
    gpg --quiet --decrypt "$BASE/backups/migrate_seed.db.gpg" > "$BASE/data/secretary.db.new"
    python3 -c 'import sqlite3, sys; c=sqlite3.connect(sys.argv[1]); r=c.execute("PRAGMA integrity_check;").fetchone(); c.close(); sys.exit(0 if r and r[0]=="ok" else 1)' "$BASE/data/secretary.db.new"
    mv -f "$BASE/data/secretary.db.new" "$BASE/data/secretary.db"
    chmod 600 "$BASE/data/secretary.db"
fi

systemctl --user enable --now mySecretaryHubPodman.service mySecretaryBackup.timer
sleep 2
podman ps --filter name=mySecretaryHub --format "{{.Names}} {{.Status}}"
REMOTE

echo "MIGRATION_COMPLETE: VM Hub active. Laptop can now run spoke-only: systemctl --user enable --now mySecretarySpoke.service"
