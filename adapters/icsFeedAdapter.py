"""RFC 5545 ICS read-only feed adapter with DNS-rebinding & redirect-proof HTTPS."""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import urllib.parse
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, Sequence
from zoneinfo import ZoneInfo

from core.memoryStore import MemoryStore
from ports.schedulePort import ScheduleEvent, SchedulePort, TaskItem

HttpTextFn = Callable[[str, float], str]


def _isGlobalPublicIp(ipStr: str) -> bool:
    ip = ipaddress.ip_address(ipStr)
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _resolveAndPinHttpsHost(
    url: str,
    *,
    resolver: Callable[..., list[tuple[Any, ...]]] | None = None,
) -> tuple[str, int, str, str]:
    """Validate https URL, resolve DNS, block any private/loopback IP, return (host, port, path, pinnedIp)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"ICS feed URL must use https:// scheme, got {parsed.scheme!r}")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("ICS feed URL missing hostname")
    if host.lower() in {"localhost", "metadata.google.internal"}:
        raise ValueError(f"Blocked internal ICS feed host: {host}")

    port = parsed.port or 443
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    try:
        ipObj = ipaddress.ip_address(host)
        if not _isGlobalPublicIp(str(ipObj)):
            raise ValueError(f"Blocked non-public IP in ICS feed URL: {host}")
        return host, port, path, str(ipObj)
    except ValueError as exc:
        if "Blocked non-public IP" in str(exc):
            raise

    getaddr = resolver or socket.getaddrinfo
    infos = getaddr(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError(f"DNS resolution returned no addresses for {host}")

    resolvedIps: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ipStr = str(sockaddr[0])
        if not _isGlobalPublicIp(ipStr):
            raise ValueError(f"Blocked DNS-resolved non-public IP {ipStr} for host {host}")
        resolvedIps.append(ipStr)

    return host, port, path, resolvedIps[0]


class _PinnedSniHttpsConnection(http.client.HTTPSConnection):
    """Connects directly to the pre-verified IP while validating TLS SNI against hostname."""

    def __init__(
        self,
        *,
        connectIp: str,
        sniHost: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(connectIp, port=port, timeout=timeout, context=context)
        self._connectIp = connectIp
        self._sniHost = sniHost

    def connect(self) -> None:
        sock = socket.create_connection((self._connectIp, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(sock, server_hostname=self._sniHost)


def _defaultFetchHttpsText(url: str, timeoutSec: float) -> str:
    host, port, path, pinnedIp = _resolveAndPinHttpsHost(url)
    ctx = ssl.create_default_context()
    conn = _PinnedSniHttpsConnection(
        connectIp=pinnedIp,
        sniHost=host,
        port=port,
        timeout=timeoutSec,
        context=ctx,
    )
    try:
        conn.request("GET", path, headers={"Host": host, "Accept": "text/calendar"})
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            raise ValueError(f"Blocked HTTP redirect ({resp.status}) on ICS feed")
        if resp.status >= 400:
            raise RuntimeError(f"ICS feed HTTP {resp.status}")
        return resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
    finally:
        conn.close()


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
    """Read-only ICS calendar feed reader with DNS-rebinding SSRF protection."""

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
            parsed = urllib.parse.urlparse(feedUrl)
            if parsed.scheme.lower() != "https" or not (parsed.hostname or "").strip():
                raise ValueError(f"ICS feed URL must be valid https:// URL, got {feedUrl!r}")
            host = (parsed.hostname or "").strip()
            if host.lower() in {"localhost", "metadata.google.internal"}:
                raise ValueError(f"Blocked internal ICS feed host: {host}")
            try:
                if not _isGlobalPublicIp(host):
                    raise ValueError(f"Blocked non-public IP in ICS feed URL: {host}")
            except ValueError as exc:
                if "Blocked non-public IP" in str(exc):
                    raise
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
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE;")
            try:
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
                store._conn.execute("COMMIT;")
            except Exception:
                store._conn.execute("ROLLBACK;")
                raise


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
