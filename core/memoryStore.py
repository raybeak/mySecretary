"""Thread-safe SQLite WAL memory core, FTS5 index, atomic budget/queue transactions, and permissions."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.models import (
    DeviceQueueItem,
    Episode,
    ModelTier,
    PolicyTier,
    SemanticFact,
    TokenUsageRecord,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    createdAt TEXT NOT NULL,
    device TEXT NOT NULL,
    domainTag TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    metadataJson TEXT NOT NULL DEFAULT '{}'
);

CREATE VIRTUAL TABLE IF NOT EXISTS episodesFts USING fts5(
    content,
    domainTag UNINDEXED,
    device UNINDEXED,
    content='episodes',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS episodesAi AFTER INSERT ON episodes BEGIN
    INSERT INTO episodesFts(rowid, content, domainTag, device)
    VALUES (new.id, new.content, new.domainTag, new.device);
END;

CREATE TRIGGER IF NOT EXISTS episodesAd AFTER DELETE ON episodes BEGIN
    INSERT INTO episodesFts(episodesFts, rowid, content, domainTag, device)
    VALUES ('delete', old.id, old.content, old.domainTag, old.device);
END;

CREATE TRIGGER IF NOT EXISTS episodesAu AFTER UPDATE ON episodes BEGIN
    INSERT INTO episodesFts(episodesFts, rowid, content, domainTag, device)
    VALUES ('delete', old.id, old.content, old.domainTag, old.device);
    INSERT INTO episodesFts(rowid, content, domainTag, device)
    VALUES (new.id, new.content, new.domainTag, new.device);
END;

CREATE TABLE IF NOT EXISTS semanticFacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    updatedAt TEXT NOT NULL,
    domainTag TEXT NOT NULL,
    factKey TEXT NOT NULL,
    factValue TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    sourceDevice TEXT NOT NULL,
    UNIQUE(domainTag, factKey)
);

CREATE TABLE IF NOT EXISTS scheduleCache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    externalId TEXT NOT NULL,
    title TEXT NOT NULL,
    startIso TEXT NOT NULL,
    endIso TEXT NOT NULL,
    domainTag TEXT NOT NULL,
    rawJson TEXT NOT NULL,
    syncedAt TEXT NOT NULL,
    UNIQUE(source, externalId)
);

CREATE TABLE IF NOT EXISTS tokenLedger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recordedAt TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    tier TEXT NOT NULL,
    inputTokens INTEGER NOT NULL,
    cachedTokens INTEGER NOT NULL,
    outputTokens INTEGER NOT NULL,
    costUsd REAL NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'SETTLED',
    expiresAt TEXT
);

CREATE INDEX IF NOT EXISTS idxTokenLedgerRecordedAt ON tokenLedger(recordedAt);

CREATE TABLE IF NOT EXISTS deviceQueue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    createdAt TEXT NOT NULL,
    expiresAt TEXT NOT NULL,
    targetDevice TEXT NOT NULL,
    toolName TEXT NOT NULL,
    tier INTEGER NOT NULL,
    payloadJson TEXT NOT NULL,
    status TEXT NOT NULL,
    resultJson TEXT
);

CREATE INDEX IF NOT EXISTS idxDeviceQueueTargetStatus ON deviceQueue(targetDevice, status);

CREATE TABLE IF NOT EXISTS botState (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS processedUpdates (
    updateId INTEGER PRIMARY KEY,
    processedAt TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS briefingRuns (
    runDate TEXT NOT NULL,
    profileName TEXT NOT NULL,
    kind TEXT NOT NULL,
    sentAt TEXT NOT NULL,
    PRIMARY KEY (runDate, profileName, kind)
);
"""


def _utcNowIso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _restrictFilePermissions(dbPath: Path) -> None:
    """Enforce 0700 on private DB parent directory (if non-shared) and 0600 on DB files."""
    parent = dbPath.parent
    if parent.name not in {"tmp", "var"} and parent != Path("/tmp"):
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{dbPath}{suffix}")
        if p.exists():
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass


class MemoryStore:
    """Thread-safe SQLite WAL persistence with explicit locking and atomic transactions."""

    def __init__(self, dbPath: Path) -> None:
        resolved = Path(dbPath).expanduser().resolve()
        if resolved == Path("/dev/shm") or resolved.is_relative_to(Path("/dev/shm")):
            raise ValueError("Refusing to store persistent SQLite DB inside /dev/shm")
        self.dbPath = resolved
        self.dbPath.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.dbPath),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
        _restrictFilePermissions(self.dbPath)

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, excType: object, excVal: object, excTb: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying SQLite connection safely."""
        with self._lock:
            self._conn.close()

    def initSchema(self) -> None:
        """Create tables, indexes, and FTS5 triggers idempotently."""
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)
            cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(tokenLedger);").fetchall()
            }
            if "status" not in cols:
                self._conn.execute(
                    "ALTER TABLE tokenLedger ADD COLUMN status TEXT NOT NULL DEFAULT 'SETTLED';"
                )
            if "expiresAt" not in cols:
                self._conn.execute("ALTER TABLE tokenLedger ADD COLUMN expiresAt TEXT;")
            _restrictFilePermissions(self.dbPath)

    def journalMode(self) -> str:
        """Return active SQLite journal_mode (expected: 'wal')."""
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]) if row else ""

    def listTables(self) -> set[str]:
        """Return existing user table names."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view');"
            ).fetchall()
            return {str(r["name"]) for r in rows}

    def addEpisode(
        self,
        *,
        device: str,
        domainTag: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
        createdAt: datetime | None = None,
    ) -> Episode:
        """Insert a conversational or operational episode into SQLite + FTS5."""
        ts = _utcNowIso(createdAt)
        metaStr = json.dumps(metadata or {}, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO episodes (createdAt, device, domainTag, role, content, metadataJson)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (ts, device, domainTag, role, content, metaStr),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
        return Episode(
            id=int(cur.lastrowid),
            createdAt=ts,
            device=device,
            domainTag=domainTag,
            role=role,
            content=content,
            metadataJson=metaStr,
        )

    def searchEpisodes(
        self,
        query: str,
        *,
        domainTags: tuple[str, ...] | None = None,
        limit: int = 10,
    ) -> list[Episode]:
        """Search episodes via FTS5 with optional domainTag isolation."""
        with self._lock:
            if domainTags:
                placeholders = ",".join("?" for _ in domainTags)
                sql = f"""
                    SELECT e.id, e.createdAt, e.device, e.domainTag, e.role, e.content, e.metadataJson
                    FROM episodesFts f
                    JOIN episodes e ON e.id = f.rowid
                    WHERE episodesFts MATCH ? AND e.domainTag IN ({placeholders})
                    ORDER BY bm25(episodesFts), e.id DESC
                    LIMIT ?
                """
                params: list[Any] = [query, *domainTags, limit]
            else:
                sql = """
                    SELECT e.id, e.createdAt, e.device, e.domainTag, e.role, e.content, e.metadataJson
                    FROM episodesFts f
                    JOIN episodes e ON e.id = f.rowid
                    WHERE episodesFts MATCH ?
                    ORDER BY bm25(episodesFts), e.id DESC
                    LIMIT ?
                """
                params = [query, limit]

            rows = self._conn.execute(sql, params).fetchall()
        return [
            Episode(
                id=int(r["id"]),
                createdAt=str(r["createdAt"]),
                device=str(r["device"]),
                domainTag=str(r["domainTag"]),
                role=str(r["role"]),
                content=str(r["content"]),
                metadataJson=str(r["metadataJson"]),
            )
            for r in rows
        ]

    def upsertFact(
        self,
        *,
        domainTag: str,
        factKey: str,
        factValue: str,
        sourceDevice: str,
        confidence: float = 1.0,
        updatedAt: datetime | None = None,
    ) -> SemanticFact:
        """Insert or update a structured long-term fact."""
        ts = _utcNowIso(updatedAt)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT INTO semanticFacts (updatedAt, domainTag, factKey, factValue, confidence, sourceDevice)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(domainTag, factKey) DO UPDATE SET
                        updatedAt = excluded.updatedAt,
                        factValue = excluded.factValue,
                        confidence = excluded.confidence,
                        sourceDevice = excluded.sourceDevice
                    """,
                    (ts, domainTag, factKey, factValue, confidence, sourceDevice),
                )
                row = self._conn.execute(
                    """
                    SELECT id, updatedAt, domainTag, factKey, factValue, confidence, sourceDevice
                    FROM semanticFacts WHERE domainTag = ? AND factKey = ?
                    """,
                    (domainTag, factKey),
                ).fetchone()
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
        assert row is not None
        return SemanticFact(
            id=int(row["id"]),
            updatedAt=str(row["updatedAt"]),
            domainTag=str(row["domainTag"]),
            factKey=str(row["factKey"]),
            factValue=str(row["factValue"]),
            confidence=float(row["confidence"]),
            sourceDevice=str(row["sourceDevice"]),
        )

    def getFacts(self, domainTags: tuple[str, ...] | None = None) -> list[SemanticFact]:
        """Return stored semantic facts filtered optionally by domainTags."""
        with self._lock:
            if domainTags:
                placeholders = ",".join("?" for _ in domainTags)
                sql = f"""
                    SELECT id, updatedAt, domainTag, factKey, factValue, confidence, sourceDevice
                    FROM semanticFacts
                    WHERE domainTag IN ({placeholders})
                    ORDER BY updatedAt DESC, id DESC
                """
                rows = self._conn.execute(sql, list(domainTags)).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, updatedAt, domainTag, factKey, factValue, confidence, sourceDevice
                    FROM semanticFacts
                    ORDER BY updatedAt DESC, id DESC
                    """
                ).fetchall()

        return [
            SemanticFact(
                id=int(r["id"]),
                updatedAt=str(r["updatedAt"]),
                domainTag=str(r["domainTag"]),
                factKey=str(r["factKey"]),
                factValue=str(r["factValue"]),
                confidence=float(r["confidence"]),
                sourceDevice=str(r["sourceDevice"]),
            )
            for r in rows
        ]

    def recordTokenUsage(
        self,
        *,
        provider: str,
        model: str,
        tier: ModelTier,
        inputTokens: int,
        cachedTokens: int,
        outputTokens: int,
        costUsd: float,
        note: str = "",
        recordedAt: datetime | None = None,
        status: str = "SETTLED",
        expiresAt: datetime | None = None,
    ) -> TokenUsageRecord:
        """Append a token usage entry to tokenLedger."""
        ts = _utcNowIso(recordedAt)
        expIso = _utcNowIso(expiresAt) if expiresAt is not None else None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO tokenLedger (
                        recordedAt, provider, model, tier,
                        inputTokens, cachedTokens, outputTokens, costUsd, note, status, expiresAt
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts,
                        provider,
                        model,
                        tier.value,
                        inputTokens,
                        cachedTokens,
                        outputTokens,
                        costUsd,
                        note,
                        status,
                        expIso,
                    ),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
        return TokenUsageRecord(
            id=int(cur.lastrowid),
            recordedAt=ts,
            provider=provider,
            model=model,
            tier=tier,
            inputTokens=inputTokens,
            cachedTokens=cachedTokens,
            outputTokens=outputTokens,
            costUsd=costUsd,
            note=note,
        )

    def getSpendSummary(self, now: datetime | None = None) -> tuple[float, float]:
        """Return (dailySpendUsd, monthlySpendUsd) counting SETTLED + active RESERVED rows."""
        ref = now or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        refUtc = ref.astimezone(timezone.utc)
        nowIso = refUtc.isoformat()
        dayStart = refUtc.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        monthStart = refUtc.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()

        with self._lock:
            dailyRow = self._conn.execute(
                """
                SELECT COALESCE(SUM(costUsd), 0.0) AS total
                FROM tokenLedger
                WHERE recordedAt >= ?
                  AND (status = 'SETTLED' OR (status = 'RESERVED' AND (expiresAt IS NULL OR expiresAt > ?)))
                """,
                (dayStart, nowIso),
            ).fetchone()
            monthlyRow = self._conn.execute(
                """
                SELECT COALESCE(SUM(costUsd), 0.0) AS total
                FROM tokenLedger
                WHERE recordedAt >= ?
                  AND (status = 'SETTLED' OR (status = 'RESERVED' AND (expiresAt IS NULL OR expiresAt > ?)))
                """,
                (monthStart, nowIso),
            ).fetchone()
        return (
            float(dailyRow["total"]) if dailyRow else 0.0,
            float(monthlyRow["total"]) if monthlyRow else 0.0,
        )

    def enqueueDeviceJob(
        self,
        *,
        targetDevice: str,
        toolName: str,
        tier: PolicyTier,
        payload: dict[str, Any],
        ttlSeconds: int = 86_400,
        now: datetime | None = None,
    ) -> DeviceQueueItem:
        """Persist a job for an offline spoke with explicit TTL."""
        ref = now or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        createdIso = ref.astimezone(timezone.utc).isoformat()
        expiresIso = (ref + timedelta(seconds=ttlSeconds)).astimezone(timezone.utc).isoformat()
        payloadStr = json.dumps(payload, ensure_ascii=False)
        status = "PENDING_DEVICE_ONLINE"

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO deviceQueue (
                        createdAt, expiresAt, targetDevice, toolName, tier, payloadJson, status, resultJson
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (createdIso, expiresIso, targetDevice, toolName, int(tier), payloadStr, status),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
        return DeviceQueueItem(
            id=int(cur.lastrowid),
            createdAt=createdIso,
            expiresAt=expiresIso,
            targetDevice=targetDevice,
            toolName=toolName,
            tier=tier,
            payloadJson=payloadStr,
            status=status,
            resultJson=None,
        )

    def drainPendingJobs(
        self,
        targetDevice: str,
        *,
        now: datetime | None = None,
    ) -> list[DeviceQueueItem]:
        """Atomically expire stale jobs and claim active jobs (PENDING -> RUNNING)."""
        nowIso = _utcNowIso(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    UPDATE deviceQueue
                    SET status = 'EXPIRED'
                    WHERE targetDevice = ? AND status = 'PENDING_DEVICE_ONLINE' AND expiresAt <= ?
                    """,
                    (targetDevice, nowIso),
                )
                rows = self._conn.execute(
                    """
                    SELECT id, createdAt, expiresAt, targetDevice, toolName, tier, payloadJson, status, resultJson
                    FROM deviceQueue
                    WHERE targetDevice = ? AND status = 'PENDING_DEVICE_ONLINE'
                    ORDER BY id ASC
                    """,
                    (targetDevice,),
                ).fetchall()
                if rows:
                    ids = [int(r["id"]) for r in rows]
                    placeholders = ",".join("?" for _ in ids)
                    self._conn.execute(
                        f"UPDATE deviceQueue SET status = 'RUNNING' WHERE id IN ({placeholders}) AND status = 'PENDING_DEVICE_ONLINE'",
                        ids,
                    )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

        return [
            DeviceQueueItem(
                id=int(r["id"]),
                createdAt=str(r["createdAt"]),
                expiresAt=str(r["expiresAt"]),
                targetDevice=str(r["targetDevice"]),
                toolName=str(r["toolName"]),
                tier=PolicyTier(int(r["tier"])),
                payloadJson=str(r["payloadJson"]),
                status="RUNNING",
                resultJson=str(r["resultJson"]) if r["resultJson"] is not None else None,
            )
            for r in rows
        ]

    def markJobDone(
        self,
        jobId: int,
        *,
        status: str = "COMPLETED",
        result: dict[str, Any] | None = None,
    ) -> None:
        """Update status and JSON result of a queued device job."""
        resultStr = json.dumps(result, ensure_ascii=False) if result is not None else None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    "UPDATE deviceQueue SET status = ?, resultJson = ? WHERE id = ?",
                    (status, resultStr, jobId),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def getBotState(self, key: str) -> str | None:
        """Read persisted bot state value."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM botState WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else None

    def setBotState(self, key: str, value: str) -> None:
        """Persist bot state key/value atomically."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT INTO botState (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def isUpdateProcessed(self, updateId: int) -> bool:
        """Return True if updateId has already completed processing."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processedUpdates WHERE updateId = ?", (updateId,)
            ).fetchone()
            return row is not None

    def markUpdateProcessed(self, updateId: int, now: datetime | None = None) -> bool:
        """Record a successfully processed Telegram update_id idempotently."""
        ts = _utcNowIso(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO processedUpdates (updateId, processedAt) VALUES (?, ?)",
                    (updateId, ts),
                )
                self._conn.execute("COMMIT;")
                return cur.rowcount == 1
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def tryClaimBriefingSlot(
        self,
        *,
        runDate: str,
        profileName: str,
        kind: str = "morning_briefing",
        now: datetime | None = None,
    ) -> bool:
        """Atomically claim a once-per-day proactive briefing slot."""
        ts = _utcNowIso(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO briefingRuns (runDate, profileName, kind, sentAt)
                    VALUES (?, ?, ?, ?)
                    """,
                    (runDate, profileName, kind, ts),
                )
                self._conn.execute("COMMIT;")
                return cur.rowcount == 1
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def releaseBriefingSlot(
        self,
        *,
        runDate: str,
        profileName: str,
        kind: str = "morning_briefing",
    ) -> None:
        """Release a claimed briefing slot if generation or delivery failed."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    "DELETE FROM briefingRuns WHERE runDate = ? AND profileName = ? AND kind = ?",
                    (runDate, profileName, kind),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
