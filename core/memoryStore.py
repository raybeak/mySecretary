"""SQLite WAL memory core, FTS5 episode index, token ledger, and durable device queue."""

from __future__ import annotations

import json
import sqlite3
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
    note TEXT NOT NULL DEFAULT ''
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
"""


def _utcNowIso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


class MemoryStore:
    """Thread-safe SQLite WAL persistence for cross-device context and ledgers."""

    def __init__(self, dbPath: Path) -> None:
        self.dbPath = Path(dbPath)
        self.dbPath.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.dbPath))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, excType: object, excVal: object, excTb: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    def initSchema(self) -> None:
        """Create tables, indexes, and FTS5 triggers idempotently."""
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()

    def journalMode(self) -> str:
        """Return active SQLite journal_mode (expected: 'wal')."""
        row = self._conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]) if row else ""

    def listTables(self) -> set[str]:
        """Return existing user table names."""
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
        cur = self._conn.execute(
            """
            INSERT INTO episodes (createdAt, device, domainTag, role, content, metadataJson)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ts, device, domainTag, role, content, metaStr),
        )
        self._conn.commit()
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
        self._conn.commit()
        row = self._conn.execute(
            """
            SELECT id, updatedAt, domainTag, factKey, factValue, confidence, sourceDevice
            FROM semanticFacts WHERE domainTag = ? AND factKey = ?
            """,
            (domainTag, factKey),
        ).fetchone()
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
    ) -> TokenUsageRecord:
        """Append a token usage entry to tokenLedger."""
        ts = _utcNowIso(recordedAt)
        cur = self._conn.execute(
            """
            INSERT INTO tokenLedger (
                recordedAt, provider, model, tier,
                inputTokens, cachedTokens, outputTokens, costUsd, note
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            ),
        )
        self._conn.commit()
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
        """Return (dailySpendUsd, monthlySpendUsd) for the UTC day and month of `now`."""
        ref = now or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        refUtc = ref.astimezone(timezone.utc)

        dayStart = refUtc.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        monthStart = refUtc.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()

        dailyRow = self._conn.execute(
            "SELECT COALESCE(SUM(costUsd), 0.0) AS total FROM tokenLedger WHERE recordedAt >= ?",
            (dayStart,),
        ).fetchone()
        monthlyRow = self._conn.execute(
            "SELECT COALESCE(SUM(costUsd), 0.0) AS total FROM tokenLedger WHERE recordedAt >= ?",
            (monthStart,),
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

        cur = self._conn.execute(
            """
            INSERT INTO deviceQueue (
                createdAt, expiresAt, targetDevice, toolName, tier, payloadJson, status, resultJson
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (createdIso, expiresIso, targetDevice, toolName, int(tier), payloadStr, status),
        )
        self._conn.commit()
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
        """Expire stale jobs and return active pending jobs for targetDevice."""
        nowIso = _utcNowIso(now)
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
        self._conn.commit()

        return [
            DeviceQueueItem(
                id=int(r["id"]),
                createdAt=str(r["createdAt"]),
                expiresAt=str(r["expiresAt"]),
                targetDevice=str(r["targetDevice"]),
                toolName=str(r["toolName"]),
                tier=PolicyTier(int(r["tier"])),
                payloadJson=str(r["payloadJson"]),
                status=str(r["status"]),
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
        self._conn.execute(
            "UPDATE deviceQueue SET status = ?, resultJson = ? WHERE id = ?",
            (status, resultStr, jobId),
        )
        self._conn.commit()
