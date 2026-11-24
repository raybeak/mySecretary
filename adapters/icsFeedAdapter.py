"""RFC 5545 ICS read-only feed adapter and cross-source CompositeScheduleService."""

from __future__ import annotations

import ipaddress
import json
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, Sequence
from zoneinfo import ZoneInfo

from core.memoryStore import MemoryStore
from ports.schedulePort import ScheduleEvent, SchedulePort, TaskItem

HttpTextFn = Callable[[str, float], str]


def _validateHttpsFeedUrl(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"ICS feed URL must use https:// scheme, got {parsed.scheme!r}")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("ICS feed URL missing hostname")
    if host.lower() in {"localhost", "metadata.google.internal"}:
        raise ValueError(f"Blocked internal ICS feed host: {host}")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ValueError(f"Blocked non-public IP in ICS feed URL: {host}")
    except ValueError as exc:
        if "Blocked non-public IP" in str(exc):
            raise
    return url


def _defaultFetchHttpsText(url: str, timeoutSec: float) -> str:
    safeUrl = _validateHttpsFeedUrl(url)
    req = urllib.request.Request(safeUrl, headers={"Accept": "text/calendar"})
    with urllib.request.urlopen(req, timeout=timeoutSec) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _unfoldIcsLines(icsText: str) -> list[str]:
    normalized = icsText.replace("\r\n", "\n").replace("\r", "\n")
    unfolded: list[str] = []
    for rawLine in normalized.split("\n"):
        if rawLine.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += rawLine[1:]
        else:
            unfolded.append(rawLine)
    return unfolded


def _parseIcsTimestamp(propParams: str, value: str, defaultTz: str) -> tuple[datetime, bool]:
    """Parse RFC 5545 DATE or DATE-TIME value into UTC datetime and isAllDay flag."""
    val = value.strip()
    tzName = defaultTz
    for part in propParams.split(";"):
        if part.upper().startswith("TZID="):
            tzName = part.split("=", 1)[1].strip() or defaultTz

    if len(val) == 8 and val.isdigit():
        d = datetime.strptime(val, "%Y%m%d")
        return d.replace(tzinfo=ZoneInfo(tzName)).astimezone(timezone.utc), True

    if val.endswith("Z"):
        dt = datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return dt, False

    if "T" in val:
        dt = datetime.strptime(val, "%Y%m%dT%H%M%S")
        return dt.replace(tzinfo=ZoneInfo(tzName)).astimezone(timezone.utc), False

    raise ValueError(f"Unsupported ICS timestamp format: {value!r}")


def _unescapeIcsText(raw: str) -> str:
    return (
        raw.replace("\\n", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def parseIcsEvents(
    icsText: str,
    *,
    source: str,
    domainTag: str,
    defaultTz: str = "Asia/Seoul",
) -> list[ScheduleEvent]:
    """Parse RFC 5545 VEVENT blocks into read-only ScheduleEvent records."""
    events: list[ScheduleEvent] = []
    current: dict[str, tuple[str, str]] | None = None

    for line in _unfoldIcsLines(icsText):
        upper = line.strip().upper()
        if upper == "BEGIN:VEVENT":
            current = {}
            continue
        if upper == "END:VEVENT":
            if current is not None and "DTSTART" in current:
                startParams, startVal = current["DTSTART"]
                startAt, isAllDay = _parseIcsTimestamp(startParams, startVal, defaultTz)
                if "DTEND" in current:
                    endParams, endVal = current["DTEND"]
                    endAt, _ = _parseIcsTimestamp(endParams, endVal, defaultTz)
                else:
                    endAt = startAt + (timedelta(days=1) if isAllDay else timedelta(hours=1))

                uid = current.get("UID", ("", ""))[1].strip() or f"{source}:{startAt.isoformat()}"
                summary = _unescapeIcsText(current.get("SUMMARY", ("", "(No title)"))[1].strip())
                location = _unescapeIcsText(current.get("LOCATION", ("", ""))[1].strip())
                events.append(
                    ScheduleEvent(
                        externalId=uid,
                        source=source,
                        title=summary,
                        startAt=startAt,
                        endAt=endAt,
                        domainTag=domainTag,
                        readOnly=True,
                        location=location,
                    )
                )
            current = None
            continue

        if current is None or ":" not in line:
            continue

        left, value = line.split(":", 1)
        if ";" in left:
            name, params = left.split(";", 1)
        else:
            name, params = left, ""
        current[name.strip().upper()] = (params, value)

    return events


class IcsFeedAdapter:
    """Read-only ICS calendar feed reader with optional SQLite cache sync."""

    def __init__(
        self,
        *,
        sourceName: str,
        feedUrl: str | None = None,
        localFilePath: Path | None = None,
        domainTag: str = "school",
        defaultTz: str = "Asia/Seoul",
        fetchText: HttpTextFn | None = None,
        timeoutSec: float = 15.0,
    ) -> None:
        if bool(feedUrl) == bool(localFilePath):
            raise ValueError("Specify exactly one of feedUrl or localFilePath")
        if feedUrl is not None:
            _validateHttpsFeedUrl(feedUrl)
        self.sourceName = sourceName
        self.feedUrl = feedUrl
        self.localFilePath = localFilePath
        self.domainTag = domainTag
        self.defaultTz = defaultTz
        self._fetchText = fetchText or _defaultFetchHttpsText
        self._timeoutSec = timeoutSec

    async def listEvents(
        self,
        startAt: datetime,
        endAt: datetime,
        *,
        store: MemoryStore | None = None,
    ) -> list[ScheduleEvent]:
        """Fetch/parse ICS feed and filter events overlapping [startAt, endAt]."""
        if self.feedUrl is not None:
            _validateHttpsFeedUrl(self.feedUrl)
            icsText = self._fetchText(self.feedUrl, self._timeoutSec)
        else:
            assert self.localFilePath is not None
            icsText = self.localFilePath.read_text(encoding="utf-8")

        allEvents = parseIcsEvents(
            icsText,
            source=self.sourceName,
            domainTag=self.domainTag,
            defaultTz=self.defaultTz,
        )
        if store is not None:
            self._cacheEvents(store, allEvents)

        sUtc = startAt.astimezone(timezone.utc) if startAt.tzinfo else startAt.replace(tzinfo=timezone.utc)
        eUtc = endAt.astimezone(timezone.utc) if endAt.tzinfo else endAt.replace(tzinfo=timezone.utc)
        return [ev for ev in allEvents if ev.startAt < eUtc and ev.endAt > sUtc]

    @staticmethod
    def _cacheEvents(store: MemoryStore, events: list[ScheduleEvent]) -> None:
        syncedAt = datetime.now(timezone.utc).isoformat()
        for ev in events:
            raw = json.dumps(
                {
                    "title": ev.title,
                    "location": ev.location,
                    "readOnly": ev.readOnly,
                },
                ensure_ascii=False,
            )
            store._conn.execute(
                """
                INSERT INTO scheduleCache (
                    source, externalId, title, startIso, endIso, domainTag, rawJson, syncedAt
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, externalId) DO UPDATE SET
                    title = excluded.title,
                    startIso = excluded.startIso,
                    endIso = excluded.endIso,
                    domainTag = excluded.domainTag,
                    rawJson = excluded.rawJson,
                    syncedAt = excluded.syncedAt
                """,
                (
                    ev.source,
                    ev.externalId,
                    ev.title,
                    ev.startAt.isoformat(),
                    ev.endAt.isoformat(),
                    ev.domainTag,
                    raw,
                    syncedAt,
                ),
            )
        store._conn.commit()


class CompositeScheduleService:
    """Merges mutable Google SchedulePort with read-only ICS feeds."""

    def __init__(
        self,
        primary: SchedulePort,
        icsFeeds: Sequence[IcsFeedAdapter] = (),
        *,
        store: MemoryStore | None = None,
    ) -> None:
        self.primary = primary
        self.icsFeeds = tuple(icsFeeds)
        self.store = store

    async def listAllEvents(
        self, startAt: datetime, endAt: datetime
    ) -> list[ScheduleEvent]:
        """List merged and chronologically sorted events from all sources."""
        merged = list(await self.primary.listEvents(startAt, endAt))
        for feed in self.icsFeeds:
            merged.extend(await feed.listEvents(startAt, endAt, store=self.store))
        merged.sort(key=lambda ev: (ev.startAt, ev.endAt, ev.title))
        return merged

    async def detectConflicts(
        self, startAt: datetime, endAt: datetime
    ) -> list[ScheduleEvent]:
        """Detect overlaps across Google Calendar AND read-only ICS feeds."""
        sUtc = startAt.astimezone(timezone.utc) if startAt.tzinfo else startAt.replace(tzinfo=timezone.utc)
        eUtc = endAt.astimezone(timezone.utc) if endAt.tzinfo else endAt.replace(tzinfo=timezone.utc)
        allEvents = await self.listAllEvents(sUtc, eUtc)
        return [ev for ev in allEvents if ev.startAt < eUtc and ev.endAt > sUtc]

    async def getDailyAgenda(
        self, targetDate: date, tzName: str = "Asia/Seoul"
    ) -> tuple[list[ScheduleEvent], list[TaskItem]]:
        """Return merged events for `targetDate` in `tzName` alongside open tasks."""
        tz = ZoneInfo(tzName)
        dayStart = datetime.combine(targetDate, time.min, tzinfo=tz).astimezone(timezone.utc)
        dayEnd = datetime.combine(targetDate + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc)
        events = await self.listAllEvents(dayStart, dayEnd)
        tasks = await self.primary.listTasks(includeCompleted=False)
        return events, tasks
