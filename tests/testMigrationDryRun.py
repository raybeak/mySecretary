"""Unit tests for Unit 5 (COA 5C): Containerfile hygiene, deploy scripts, and dry-run checks."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from core.memoryStore import MemoryStore

REPO_ROOT = Path(__file__).resolve().parent.parent


def testContainerfileAndIgnoreEnforceSplitPlaneSecurity() -> None:
    cf = (REPO_ROOT / "ops/Containerfile").read_text(encoding="utf-8")
    assert "python:3.12-slim-bookworm" in cf
    assert "MYSECRETARY_DISABLE_AGY_CLI=1" in cf
    assert "USER secretary" in cf
    assert ".env" not in cf

    ignore = (REPO_ROOT / ".containerignore").read_text(encoding="utf-8")
    for pattern in (".env", ".env.*", "*token*.json", "data", ".git", ".venv"):
        assert pattern in ignore


def testDeployScriptsSyntaxAndDryRuns() -> None:
    scripts = [
        REPO_ROOT / "ops/deploy/bootstrapVm.sh",
        REPO_ROOT / "ops/deploy/backupDb.sh",
        REPO_ROOT / "ops/deploy/migrateHub.sh",
    ]
    for script in scripts:
        assert script.is_file()
        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"bash -n failed for {script}: {res.stderr}"

    bootDry = subprocess.run(
        ["bash", str(REPO_ROOT / "ops/deploy/bootstrapVm.sh"), "--dry-run", "user@100.64.0.10"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bootDry.returncode == 0
    assert "DRY_RUN bootstrapVm" in bootDry.stdout

    migDry = subprocess.run(
        ["bash", str(REPO_ROOT / "ops/deploy/migrateHub.sh"), "--dry-run", "user@100.64.0.10"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert migDry.returncode == 0
    assert "DRY_RUN migrateHub" in migDry.stdout


def testBackupScriptDryRunVerifiesSqliteWalIntegrity(tmp_path: Path) -> None:
    dbPath = tmp_path / "secretary.db"
    backupDir = tmp_path / "backups"
    with MemoryStore(dbPath) as store:
        store.initSchema()
        store.addEpisode(device="laptop", domainTag="personal", role="user", content="backup test")

    env = dict(os.environ)
    env["DRY_RUN"] = "1"
    res = subprocess.run(
        ["bash", str(REPO_ROOT / "ops/deploy/backupDb.sh"), str(dbPath), str(backupDir)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "DRY_RUN_OK integrity=ok" in res.stdout
