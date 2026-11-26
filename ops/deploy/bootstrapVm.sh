#!/usr/bin/env bash
set -euo pipefail

# Idempotent VM bootstrap for Rocky Linux 8.10 (rootless Podman) and Oracle A1 (ARM64).
# Enforces zero public inbound Hub/MCP ports and RAM-only secret injection.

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

if [[ "$DRY_RUN" == "1" ]]; then
    echo "DRY_RUN bootstrapVm target=$SSH_TARGET"
    echo "STEP1: detect dnf (Rocky 8.10) or apt-get (Oracle A1) and install podman sqlite gnupg2 rsync"
    echo "STEP2: enable loginctl linger + create ~/.local/share/mySecretary/{app,data,backups,config} (0700)"
    echo "STEP3: install systemd --user mySecretaryHubPodman.service (RAM /run/user/%U env, zero public ports)"
    echo "STEP4: install systemd --user mySecretaryBackup.timer (daily GPG-encrypted SQLite WAL backup)"
    exit 0
fi

ssh "$SSH_TARGET" 'bash -euo pipefail -s' <<'REMOTE'
if command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y podman sqlite gnupg2 rsync
elif command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -y
    sudo apt-get install -y podman sqlite3 gnupg rsync
else
    echo "Unsupported package manager (expected dnf or apt-get)" >&2
    exit 1
fi

sudo loginctl enable-linger "$USER" || true

BASE="$HOME/.local/share/mySecretary"
mkdir -p "$BASE/app" "$BASE/data" "$BASE/backups" "$BASE/config" "$HOME/.config/systemd/user"
chmod 700 "$BASE" "$BASE/data" "$BASE/backups" "$BASE/config"

# Firewall check: ensure no public Hub/MCP ports are exposed
if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld; then
    for p in 8765/tcp 8766/tcp; do
        if firewall-cmd --list-ports | grep -qw "$p"; then
            echo "WARNING: public firewalld port $p is open; remove it from public zone" >&2
        fi
    done
fi

cat > "$HOME/.config/systemd/user/mySecretaryHubPodman.service" <<'UNIT'
[Unit]
Description=mySecretary Split-Plane Cloud Hub (COA 5C Rootless Podman)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStartPre=/bin/bash -c 'umask 077 && gpg --quiet --decrypt "%h/.local/share/mySecretary/config/.env.gpg" > "/run/user/%U/mySecretary.env" && chmod 600 "/run/user/%U/mySecretary.env"'
ExecStart=/usr/bin/podman run --rm --replace --name mySecretaryHub \
    --userns=keep-id:uid=1000,gid=1000 \
    --memory=250m \
    --read-only \
    --security-opt=no-new-privileges:true \
    --cap-drop=ALL \
    --env-file=/run/user/%U/mySecretary.env \
    -v %h/.local/share/mySecretary/data:/data \
    -v %h/.local/share/mySecretary/config:/config:ro \
    localhost/mysecretary-hub:latest
ExecStop=/usr/bin/podman stop -t 10 mySecretaryHub
ExecStopPost=/bin/bash -c 'shred -u "/run/user/%U/mySecretary.env" 2>/dev/null || rm -f "/run/user/%U/mySecretary.env"'
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
UNIT

cat > "$HOME/.config/systemd/user/mySecretaryBackup.service" <<'UNIT'
[Unit]
Description=mySecretary Daily GPG-Encrypted SQLite WAL Backup

[Service]
Type=oneshot
ExecStart=%h/.local/share/mySecretary/app/ops/deploy/backupDb.sh
UNIT

cat > "$HOME/.config/systemd/user/mySecretaryBackup.timer" <<'UNIT'
[Unit]
Description=Daily mySecretary SQLite WAL GPG Backup Timer

[Timer]
OnCalendar=*-*-* 03:30:00
Persistent=true

[Install]
WantedBy=timers.target
UNIT

systemctl --user daemon-reload
echo "VM_BOOTSTRAP_OK host=$(hostname) podman=$(podman --version)"
REMOTE
