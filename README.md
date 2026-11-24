# mySecretary

Portable, reproducible baseline for a cross-device personal secretary (`COA 3`: OpenGateway L1 + `agy` CLI Gemini 4 L2 + SQLite WAL Memory Core + Hexagonal `EnvProfile`s).

## Reproducible Quickstart

```bash
just setup
just check
```

## Secret-Safe Runtime (`envrun`)

Never place plaintext `.env` or `*token*.json` files on disk. Run commands with decrypted in-memory environment variables from `~/workspace/.env.gpg`:

```bash
source ~/.config/myos/env-helpers.sh
envrun just doctor
```

## Switching Environment Profiles

Use `profiles/personal.toml` at home, or adapt/copy `profiles/schoolExample.toml` and `profiles/workplaceExample.toml` for school or workplace constraints without modifying core code.

## Rollback & Recovery

See [recoveryRunbook.md](file:///home/raybeak/workspace/mySecretary/recoveryRunbook.md) for emergency kill switches, VM-to-Laptop cutback (< 5 min), credential/budget incident containment, and `~/myOs` baseline restoration.
