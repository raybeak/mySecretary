"""Unit tests for Unit 4 DeviceQueueService: atomic claim, TTL expiry, and profile checks."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from core.deviceQueueService import DeviceQueueService
from core.memoryStore import MemoryStore
from core.models import PolicyTier
from core.profileLoader import loadProfileByName
from ports.deviceSpokePort import SpokeCommandResult

PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"


def testOfflineQueueAtomicClaimAndProfileEnforcement(tmp_path: Path) -> None:
    base = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    sentMessages: list[str] = []

    class _FakeChat:
        async def sendMessage(self, message: Any) -> None:
            sentMessages.append(message.text)

        async def startPolling(self, onMessage: Any) -> None:
            return None

    class _OnlineSpoke:
        async def invokeTool(
            self, targetDevice: str, toolName: str, tier: PolicyTier, payload: dict[str, Any]
        ) -> SpokeCommandResult:
            return SpokeCommandResult(
                device=targetDevice,
                toolName=toolName,
                status="COMPLETED",
                output={"ok": True},
            )

    personal = loadProfileByName(PROFILES_DIR, "personal")
    school = loadProfileByName(PROFILES_DIR, "schoolExample")

    with MemoryStore(tmp_path / "queue.db") as store:
        store.initSchema()

        # School T0_READONLY profile blocks queueing T2 jobs
        schoolSvc = DeviceQueueService(
            store=store, spokePort=_OnlineSpoke(), profile=school, chatPort=_FakeChat()
        )
        with pytest.raises(PermissionError, match="T0_READONLY"):
            schoolSvc.enqueue(
                targetDevice="laptop",
                toolName="runFixedAction",
                tier=PolicyTier.T2_ASK,
                payload={"action": "git_diff_stat"},
                now=base,
            )

        svc = DeviceQueueService(
            store=store, spokePort=_OnlineSpoke(), profile=personal, chatPort=_FakeChat()
        )
        svc.enqueue(
            targetDevice="laptop",
            toolName="getSystemHealth",
            tier=PolicyTier.T0_READONLY,
            payload={},
            ttlSeconds=60,
            now=base,
        )
        validJob = svc.enqueue(
            targetDevice="laptop",
            toolName="getRepoStatus",
            tier=PolicyTier.T0_READONLY,
            payload={"repoPath": "/ws"},
            ttlSeconds=3600,
            now=base,
        )

        # Atomic claim test: first drain claims RUNNING; concurrent second drain gets []
        claimed = store.drainPendingJobs("laptop", now=base + timedelta(minutes=5))
        assert [c.id for c in claimed] == [validJob.id]
        assert claimed[0].status == "RUNNING"
        assert store.drainPendingJobs("laptop", now=base + timedelta(minutes=5)) == []

        # Enqueue a fresh job and run full heartbeat flow
        job2 = svc.enqueue(
            targetDevice="laptop",
            toolName="getSystemHealth",
            tier=PolicyTier.T0_READONLY,
            payload={},
            ttlSeconds=3600,
            now=base,
        )
        results = asyncio.run(
            svc.onDeviceHeartbeat("laptop", chatId="100000001", now=base + timedelta(minutes=5))
        )
        assert len(results) == 1
        assert results[0].toolName == "getSystemHealth"
        assert results[0].status == "COMPLETED"
        assert len(sentMessages) == 1
        assert f"#{job2.id} getSystemHealth: COMPLETED" in sentMessages[0]

        # Second heartbeat with empty queue sends no spam notification
        empty = asyncio.run(
            svc.onDeviceHeartbeat("laptop", chatId="100000001", now=base + timedelta(minutes=6))
        )
        assert empty == []
        assert len(sentMessages) == 1
