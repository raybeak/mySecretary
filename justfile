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

check: test validate-profiles
    @if find . -maxdepth 3 \( -name ".env" -o -name "*token*.json" \) | grep -q .; then \
        echo "ERROR: plaintext secret or token file found on disk" >&2; \
        exit 1; \
    fi
    @echo "ALL_CHECKS_PASSED"
