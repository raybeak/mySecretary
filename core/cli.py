"""Minimal stdlib CLI for reproducible Unit 0 verification and DB initialization."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from core.memoryStore import MemoryStore
from core.profileLoader import validateAllProfiles
from core.secretConfig import auditEnvKeys


def _cmdInitDb(dbPath: Path) -> int:
    with MemoryStore(dbPath) as store:
        store.initSchema()
        print(
            f"Initialized SQLite WAL at {dbPath} "
            f"(journal_mode={store.journalMode()}, tables={len(store.listTables())})"
        )
    return 0


def _cmdValidateProfiles(profilesDir: Path) -> int:
    profiles = validateAllProfiles(profilesDir)
    for prof in profiles:
        print(
            f"OK profile={prof.name} ceiling={prof.policyTierCeiling.name} "
            f"l1={prof.l1Model} l2={prof.l2Provider}:{prof.l2Model}"
        )
    return 0


def _cmdDoctor(profilesDir: Path) -> int:
    tools = ("python3", "uv", "agy", "tailscale", "gpg", "just")
    for tool in tools:
        found = shutil.which(tool)
        state = found if found else "MISSING"
        print(f"tool {tool}: {state}")

    profiles = validateAllProfiles(profilesDir)
    print(f"profiles valid: {len(profiles)}")

    audit = auditEnvKeys()
    print(f"env present keys: {', '.join(audit['present']) or 'none'}")
    print(f"env missing (Unit 1): {', '.join(audit['missingRequiredForUnit1']) or 'none'}")
    print(f"env missing (Unit 2): {', '.join(audit['missingRequiredForUnit2']) or 'none'}")
    print(f"env optional missing: {', '.join(audit['optionalMissing']) or 'none'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(prog="mySecretary")
    sub = parser.add_subparsers(dest="command", required=True)

    initParser = sub.add_parser("init-db", help="Initialize SQLite WAL schema")
    initParser.add_argument("--db", type=Path, default=Path("data/secretary.db"))

    profParser = sub.add_parser("validate-profiles", help="Validate TOML environment profiles")
    profParser.add_argument("--dir", type=Path, default=Path("profiles"))

    docParser = sub.add_parser("doctor", help="Check runtime tools, profiles, and env key names")
    docParser.add_argument("--dir", type=Path, default=Path("profiles"))

    args = parser.parse_args(argv)
    if args.command == "init-db":
        return _cmdInitDb(args.db)
    if args.command == "validate-profiles":
        return _cmdValidateProfiles(args.dir)
    if args.command == "doctor":
        return _cmdDoctor(args.dir)
    return 2


if __name__ == "__main__":
    sys.exit(main())
