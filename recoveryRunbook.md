# mySecretary Rollback & Recovery Runbook

- Scope: Emergency kill switches, VM-to-Laptop failover (< 5 min), budget/credential incident containment, and Laptop (`~/myOs`) baseline restoration.
- Format: 100% ASCII English (TTY/emergency-shell safe; zero Markdown tables).
- Governance: Never write plaintext `.env`, `*token*.json`, or decrypted credentials to disk (`shred -u` any unavoidable temporary file; use `/dev/shm` only).

---

## 1. Emergency Kill Switches (< 60s)

Use these commands first to halt all active secretary services and outbound/mesh traffic:

```bash
# Laptop or VM user services (stop and prevent restart)
systemctl --user disable --now mySecretaryHub.service mySecretarySpoke.service 2>/dev/null || true

# Rocky Linux 8.10 / Oracle A1 rootless Podman container (if running)
podman stop mySecretaryHub 2>/dev/null || true

# Optional: stop agy remote-control daemon on this host
agy remote-control stop 2>/dev/null || true

# Verify zero active MCP/Hub listeners on tailscale0 or 0.0.0.0
ss -tlnp | grep -E "8765|8766|mySecretary" || echo "CLEAN_NO_LISTENERS"
```

---

## 2. Scenario A: Cloud VM (`rocky-8.10-base` or Oracle A1) Failure / Cutback to Laptop (< 5 min)

Execute when the 1-month `rocky-8.10-base` VM expires, fails health checks, or needs immediate fallback to the Laptop Hub:

1. Stop the VM Hub (if still reachable over Tailscale):
   ```bash
   ssh rocky-vm "podman stop mySecretaryHub && systemctl --user disable --now mySecretaryHub.service" || true
   ```
2. Restore the latest GPG-encrypted SQLite WAL backup on the Laptop (never leave intermediate unencrypted staging files on disk):
   ```bash
   cd ~/workspace/mySecretary
   mkdir -p data
   umask 077
   # Replace <latest-backup.db.gpg> with the newest mirrored snapshot path
   gpg --quiet --decrypt "<latest-backup.db.gpg>" > data/secretary.db.restore
   sqlite3 data/secretary.db.restore "PRAGMA integrity_check;"   # Must output: ok
   mv -f data/secretary.db.restore data/secretary.db
   ```
3. Validate workspace hygiene, profiles, and encrypted environment keys:
   ```bash
   source ~/.config/myos/env-helpers.sh
   just check
   envrun just doctor
   ```
4. Start the Hub locally on the Laptop (once Unit 3 systemd units are installed):
   ```bash
   systemctl --user enable --now mySecretaryHub.service mySecretarySpoke.service
   ```

---

## 3. Scenario B: Budget Overrun (>$15/$17 Cap) or Credential Compromise

Execute if `tokenLedger` approaches the `$15.00` hard stop (`$17.00` OpenGateway top-up) or a bot/OAuth token is suspected leaked:

1. Inspect daily and per-model spend in SQLite without calling any LLM:
   ```bash
   sqlite3 ~/workspace/mySecretary/data/secretary.db \
     "SELECT date(recordedAt) AS day, model, COUNT(*) AS calls, ROUND(SUM(costUsd), 6) AS usd FROM tokenLedger GROUP BY 1, 2 ORDER BY 1 DESC;"
   ```
2. Freeze paid API calls by setting an immediate ledger marker (`L0`-only mode stays operational with `$0` spend) or stopping the Hub service (Section 1).
3. Rotate compromised credentials upstream:
   - Telegram `@kiloybot`: run `/revoke` in `@BotFather` to mint a replacement `TELEGRAM_BOT_TOKEN`.
   - Google OAuth 2.0: revoke/rotate `GOOGLE_OAUTH_DESKTOP_AI_ID` secret & `GOOGLE_OAUTH_REFRESH_TOKEN` in Google Cloud Console.
   - OpenGateway: revoke and regenerate `OPENGATEWAY_API_KEY` in the OpenGateway dashboard (keep provider hard cap `<= $17.00/mo`).
4. Re-encrypt updated secrets strictly in RAM tmpfs (`/dev/shm`), verify key names only, and shred the temp buffer:
   ```bash
   bash -c '
   set -euo pipefail
   umask 077
   tmp="/dev/shm/.env.rot.$$"
   trap "shred -u \"$tmp\" 2>/dev/null || rm -f \"$tmp\"" EXIT
   source ~/.config/myos/env-helpers.sh
   envview ~/workspace/.env.gpg > "$tmp"
   # Edit "$tmp" in-memory or update keys here, then re-lock:
   envlock "$tmp" ~/workspace/.env.gpg
   chmod 600 ~/workspace/.env.gpg
   envview ~/workspace/.env.gpg | grep -E "^[A-Za-z_][A-Za-z0-9_]*=" | cut -d= -f1
   '
   ```

---

## 4. Scenario C: Laptop (`~/myOs`) Baseline Restoration

Execute to remove all `mySecretary` background hooks and return the Laptop strictly to its `~/myOs` baseline:

1. Disable and stop `mySecretaryHub.service` and `mySecretarySpoke.service` (Section 1).
2. Remove unit symlinks if installed under `~/.config/systemd/user/` and reload systemd:
   ```bash
   rm -f ~/.config/systemd/user/mySecretaryHub.service ~/.config/systemd/user/mySecretarySpoke.service
   systemctl --user daemon-reload
   ```
3. Confirm no `tailscale0` MCP listeners remain:
   ```bash
   ss -tlnp | grep -E "8765|8766" || echo "CLEAN_PORTS"
   ```
4. Confirm zero plaintext `.env` or `*token*.json` files exist on disk:
   ```bash
   cd ~/workspace/mySecretary && just check
   ```

---

## 5. Scenario D: Environment Profile Isolation (`school` / `workplace` -> `personal`)

Execute if an active profile (`school` or `workplace`) restricts commands or leaks cross-domain context:

1. Switch active profile back to `profiles/personal.toml` (or `profiles/schoolExample.toml` with `policy_tier_ceiling = "T0_READONLY"` when entering untrusted networks).
2. Verify profile schema and `policy_tier_ceiling`:
   ```bash
   cd ~/workspace/mySecretary && just validate-profiles
   ```
3. Confirm `domainTag` isolation in `semanticFacts` / `episodes` queries so `work` or `school` records are excluded unless explicitly requested.

---

## 6. Post-Recovery Verification Gate

Run this single gate after any recovery procedure; all commands must exit `0`:

```bash
cd ~/workspace/mySecretary
source ~/.config/myos/env-helpers.sh
just check && envrun just doctor
if [ -f data/secretary.db ]; then sqlite3 data/secretary.db "PRAGMA integrity_check;" | grep -qx "ok"; fi
```

- `just check`: Unit tests pass + all TOML profiles validate + zero plaintext `.env` or `*token*.json` on disk.
- `envrun just doctor`: Encrypted keys resolve in memory with zero values printed.
- `PRAGMA integrity_check;`: Returns `ok` when `data/secretary.db` is present.
