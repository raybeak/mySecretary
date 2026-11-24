set shell := ["bash", "-euo", "pipefail", "-c"]

default:
    @just --list

setup:
    uv sync --frozen

test:
    uv run --frozen pytest -q

init-db db="data/secretary.db":
    uv run --frozen python -m core.cli init-db --db "{{db}}"

validate-profiles:
    uv run --frozen python -m core.cli validate-profiles

doctor:
    uv run --frozen python -m core.cli doctor

oauth-bootstrap port="0":
    uv run --frozen python -m core.cli oauth-bootstrap --port "{{port}}"

redteam:
    out="$(mktemp /tmp/mysec_redteam_XXXXXX.md)"; \
    trap 'shred -u "$out" 2>/dev/null || rm -f "$out"' EXIT; \
    timeout 240 codex exec -C . --sandbox read-only -o "$out" - <<'PROMPT'
    Perform an adversarial Red Team security and reliability audit on this repository. Report concrete findings by severity (CRITICAL/HIGH/MEDIUM/LOW) with file paths and line numbers.
    PROMPT
    cat "$out"

check: test validate-profiles
    @if find . \( -path ./.git -o -path ./.venv -o -path ./.pytest_cache \) -prune -o \
        \( -name ".env" -o \( -name ".env.*" ! -name ".env.example" \) -o -name "*token*.json" \) -print | grep -q .; then \
        echo "ERROR: plaintext secret or token file found on disk" >&2; \
        exit 1; \
    fi
    @echo "ALL_CHECKS_PASSED"
