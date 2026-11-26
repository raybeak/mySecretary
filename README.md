# mySecretary

Portable, reproducible cross-device personal secretary built on a zero-dependency Python 3.12 stdlib core (`COA 3 + COA 5C Split-Plane`).
Runs a 24/7 lightweight Cloud Hub (`L0` schedule/tasks + `L1` OpenAI-compatible gateway + `AGENTS.md` guidelines + SQLite WAL + daily GPG-encrypted backups) in rootless Podman, while keeping `T0–T2` device control and optional local `L2` CLI workers on your Laptop/Desktop over a private Tailscale mesh.

---

## 1. System Requirements

### Local Host (Laptop / Desktop — Dev & Device Spoke)
- `OS;Linux (Ubuntu 24.04/26.04, Fedora, Rocky 9+, Debian, or WSL2)`
- `Runtime;Python 3.12+ (pure stdlib runtime, dependencies = []), uv, just`
- `Security & Mesh;gpg (encrypted .env.gpg workflow), tailscale (tailscale0 private mesh)`
- `Optional L2;Local AI CLI worker (kept off cloud VPS to avoid consumer-plan auth/ToS risks)`
- `Resource Footprint;Spoke-only <= 45 MiB RSS; Local Hub+Spoke <= 250 MiB RSS`

### Cloud VM Hub (Rocky Linux 8.10+ / Ubuntu / Debian / Oracle A1 ARM64)
- `OS;Rocky Linux 8.10+ (x86_64) or Ubuntu/Debian (x86_64 / arm64)`
- `Container Runtime;Rootless Podman 4.9+ (slirp4netns, fuse-overlayfs) + systemd --user lingering`
- `Host Tools;python3.12 (or sqlite3), gpg2, rsync, tailscale, firewalld/ufw`
- `Hardware Minimum;1-2 vCPU, >= 512 MiB RAM (250 MiB container cap), >= 2 GiB free disk`
- `Network;Zero public inbound Hub/MCP ports (Telegram uses outbound HTTPS long-polling only)`

### Mobile Client (Android)
- `Chat UI;Telegram Bot (created via @BotFather; tap /start once to activate DM)`
- `Schedule Sync;Samsung Calendar (or any Google-synced calendar app) -> Google Account Calendar Sync ON; Gemini App -> Connected Apps (Google Workspace ON, Samsung Reminder OFF)`

---

## 2. How to Use

### A. Reproducible Local Setup & Verification
```bash
git clone <repo-url> mySecretary
cd mySecretary
just setup          # uv sync --frozen (exact uv.lock reproduction)
just check          # pytest + profile validation + full-depth secret scan
```

### B. Secret-Safe Runtime (Zero Plaintext on Disk)
Never place plaintext `.env` or `*token*.json` files on disk. Encrypt your variables (see `.env.example`) into `.env.gpg` and inject them in memory at runtime (e.g., via an `envrun` helper or RAM tmpfs):
```bash
envrun just doctor  # verifies tools, AGENTS.md, profiles, and key names only
```

### C. One-Time Google OAuth Bootstrap (Calendar & Tasks Sync)
1. Enable **Google Calendar API** and **Google Tasks API** in Google Cloud Console and create a **Desktop app** OAuth 2.0 Client.
2. Set the OAuth Consent Screen to **Internal** (Google Workspace) or **External -> Publish app** (avoids the 7-day `Testing` refresh-token expiry).
3. Mint `GOOGLE_OAUTH_REFRESH_TOKEN` directly into `.env.gpg` via RAM `/dev/shm`:
   ```bash
   envrun just oauth-bootstrap
   envrun uv run --frozen python -m core.cli agenda
   ```

### D. Daily Telegram Commands
- `L0 ($0 Deterministic);/today, /tasks, /add <title>, /done <id>, /profile, /budget, /help`
- `L1 (OpenAI-Compatible Gateway + AGENTS.md);Any natural-language message or voice note (guarded by SQLite BudgetGuard: $0.50/day, $10/mo soft throttle, $15/mo hard stop)`
- `L2 (Optional Local CLI);/deep <prompt> (disabled on Cloud Hub by default via MYSECRETARY_DISABLE_AGY_CLI=1)`

### E. Adapting Environment Profiles (Home / School / Workplace)
Declarative profiles live in `profiles/` (`personal.toml`, `schoolExample.toml`, `workplaceExample.toml`) so you can switch environments without changing core code:
- `personal.toml`: `T2_ASK` ceiling, `tailscale_direct`, personal domains.
- `schoolExample.toml` / `workplaceExample.toml`: `T0_READONLY` ceiling, `tailscale_derp` (TCP/443 fallback), external `.ics` calendar feed support.
```bash
envrun uv run --frozen python -m core.cli run-bot --profile personal
envrun uv run --frozen python -m core.cli run-spoke --profile personal --port 8765
```

### F. Cloud VM Deployment & Daily Backups (`COA 5C`)
```bash
# Preview steps without modifying the VM
./ops/deploy/bootstrapVm.sh --dry-run <user>@<vm-host>
./ops/deploy/migrateHub.sh --dry-run <user>@<vm-host>

# Live bootstrap + cutover (rootless Podman + daily 03:30 GPG SQLite backup)
./ops/deploy/bootstrapVm.sh <user>@<vm-host>
./ops/deploy/migrateHub.sh <user>@<vm-host>
```
Inspect the running Hub over SSH:
```bash
ssh <user>@<vm-host> 'export XDG_RUNTIME_DIR="/run/user/$(id -u)"; podman ps; podman logs --tail 20 mySecretaryHub'
```

---

## 3. Quick Fixes for Common Problems

- **API gateway returns `HTTP 401` inside Podman**:
  - *Cause*: `podman run --env-file` preserves literal surrounding quotes (`"sk-..."`) unlike shell `source`.
  - *Fix*: `core/secretConfig.py` strips matching surrounding quotes automatically. Rebuild and restart the container: `podman build -f ops/Containerfile -t localhost/mysecretary-hub:latest . && systemctl --user restart mySecretaryHubPodman.service`.
- **Telegram `HTTP 400: chat not found` or no reply**:
  - *Cause*: You have not tapped **Start (`/start`)** in your bot chat yet, or `ALLOWED_TELEGRAM_USER_ID` does not match your numeric Telegram user ID.
  - *Fix*: Send `/start` to your bot in Telegram and verify `ALLOWED_TELEGRAM_USER_ID` via `envrun just doctor`.
- **Telegram `HTTP 409: Conflict` (duplicate polling)**:
  - *Cause*: Both a local `run-bot` process and the Cloud VM container are polling the same bot token simultaneously.
  - *Fix*: Stop the local bot process so only one Hub polls Telegram at a time.
- **Rocky Linux 8 / RHEL 8 `podman build` fails with `open /etc/hosts: permission denied`**:
  - *Cause*: Some cloud base images ship `/etc/hosts` with mode `640` instead of `644`, blocking rootless Podman builds.
  - *Fix*: Run `sudo chmod 644 /etc/hosts` once on the VM and re-run `podman build`.
- **`systemctl --user restart mySecretaryHubPodman.service` fails with `status=125`**:
  - *Cause*: The previous container name `mySecretaryHub` is still in `Removing` state during a fast restart.
  - *Fix*: Ensure `--replace` is included in `podman run --rm --replace --name mySecretaryHub ...`, then run `systemctl --user daemon-reload && systemctl --user restart mySecretaryHubPodman.service`.
- **`backupDb.sh` fails with `gpg: cannot open '/dev/tty'` or `sqlite3: command not found`**:
  - *Cause*: Unattended systemd timers have no TTY for GPG trust prompts, or the `sqlite3` CLI binary is not installed.
  - *Fix*: Ensure `ops/deploy/backupDb.sh` uses `python3.12` stdlib `sqlite3.Connection.backup()` and `gpg --batch --trust-model always`, and that recipient public keys are imported into `~/.gnupg`.
- **Google OAuth `refresh_token` expires every 7 days**:
  - *Cause*: Google Cloud OAuth Consent Screen is left in `External (Testing)` mode.
  - *Fix*: Switch the Consent Screen to `Internal` (Google Workspace) or `External -> Publish app`, then re-run `envrun just oauth-bootstrap`.
- **Budget cap triggered (`Budget limit reached`)**:
  - *Cause*: `BudgetGuard` enforced its daily (`$0.50`), soft monthly (`$10.00`), or hard monthly (`$15.00`) ceiling.
  - *Fix*: Send `/budget` to inspect spend totals. All `L0` deterministic schedule/task commands remain available at `$0`.
- **GPG / hardware-key signing failure during `git commit`**:
  - *Cause*: Wrong PIN or unavailable `pinentry` TTY. Never auto-retry failed hardware-key PIN attempts.
  - *Fix*: Verify the key is inserted and run `git commit` manually once in an interactive terminal.

---

## 4. Rollback & Recovery

See [recoveryRunbook.md](recoveryRunbook.md) for emergency kill switches, VM-to-Laptop cutback (`< 5 min`), credential rotation, and host baseline restoration.
