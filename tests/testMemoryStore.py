"""Unit tests for SQLite WAL MemoryStore, FTS5, semantic facts, and deviceQueue."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.memoryStore import MemoryStore
from core.models import PolicyTier


def testWalAndIdempotentSchemaAndShmReject(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(ValueError, match="/dev/shm"):
        MemoryStore(Path("/dev/shm/bad_secretary.db"))

    dbPath = tmp_path / "secretary.db"
    with MemoryStore(dbPath) as store:
        store.initSchema()
        store.initSchema()  # idempotent
        assert store.journalMode().lower() == "wal"
        assert (dbPath.stat().st_mode & 0o777) == 0o600
        assert {
            "episodes",
            "episodesFts",
            "semanticFacts",
            "scheduleCache",
            "tokenLedger",
            "deviceQueue",
            "botState",
            "processedUpdates",
            "briefingRuns",
        } <= store.listTables()


def testEpisodesFtsAndDomainIsolation(tmp_path: Path) -> None:
    dbPath = tmp_path / "secretary.db"
    with MemoryStore(dbPath) as store:
        store.initSchema()
        store.addEpisode(
            device="laptop",
            domainTag="personal",
            role="user",
            content="Dentist appointment scheduled next Tuesday at 14:00",
        )
        store.addEpisode(
            device="desktop",
            domainTag="work",
            role="user",
            content="Sprint review appointment with robotics team",
        )

        allHits = store.searchEpisodes("appointment")
        assert len(allHits) == 2

        workOnly = store.searchEpisodes("appointment", domainTags=("work",))
        assert len(workOnly) == 1
        assert workOnly[0].domainTag == "work"


def testUpsertSemanticFact(tmp_path: Path) -> None:
    dbPath = tmp_path / "secretary.db"
    with MemoryStore(dbPath) as store:
        store.initSchema()
        store.upsertFact(
            domainTag="personal",
            factKey="calendar_sync",
            factValue="samsung_via_google",
            sourceDevice="android",
        )
        store.upsertFact(
            domainTag="personal",
            factKey="calendar_sync",
            factValue="google_calendar_v3_two_way",
            sourceDevice="laptop",
        )
        facts = store.getFacts(("personal",))
        assert len(facts) == 1
        assert facts[0].factValue == "google_calendar_v3_two_way"
        assert facts[0].sourceDevice == "laptop"


def testDeviceQueueTtlAndDrain(tmp_path: Path) -> None:
    dbPath = tmp_path / "secretary.db"
    base = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    with MemoryStore(dbPath) as store:
        store.initSchema()
        expiredJob = store.enqueueDeviceJob(
            targetDevice="laptop",
            toolName="getSwayContext",
            tier=PolicyTier.T0_READONLY,
            payload={"workspace": "1"},
            ttlSeconds=60,
            now=base,
        )
        validJob = store.enqueueDeviceJob(
            targetDevice="laptop",
            toolName="getRepoStatus",
            tier=PolicyTier.T0_READONLY,
            payload={"repo": "mySecretary"},
            ttlSeconds=3600,
            now=base,
        )

        pending = store.drainPendingJobs("laptop", now=base + timedelta(minutes=5))
        assert [j.id for j in pending] == [validJob.id]
        assert expiredJob.id != validJob.id

        store.markJobDone(validJob.id, result={"branch": "main"})
        assert store.drainPendingJobs("laptop", now=base + timedelta(minutes=6)) == []
