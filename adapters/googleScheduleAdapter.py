"""Google Calendar v3 & Google Tasks v1 SchedulePort adapter with in-memory OAuth2."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from ports.schedulePort import ScheduleEvent, SchedulePort, TaskItem

HttpJsonFn = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, dict[str, Any]]]

_TOKEN_URL = "https://oauth2.googleapis.com/token"
_CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"
_TASKS_BASE = "https://tasks.googleapis.com/tasks/v1"


class ScheduleAdapterError(RuntimeError):
    """Sanitized runtime error raised by schedule adapters (never contains secrets)."""


def _defaultHttpJson(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeoutSec: float,
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url=url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeoutSec) as resp:
            raw = resp.read().decode("utf-8") if resp.length != 0 else "{}"
            data = json.loads(raw) if raw.strip() else {}
            return int(resp.status), data
    except urllib.error.HTTPError as exc:
        errBody = exc.read().decode("utf-8", errors="replace")[:300]
        raise ScheduleAdapterError(f"HTTP {exc.code} calling Google API: {errBody}") from exc
    except urllib.error.URLError as exc:
        raise ScheduleAdapterError(f"Network error calling Google API: {exc.reason}") from exc


def _parseGoogleDatetime(raw: dict[str, Any], defaultTz: str = "Asia/Seoul") -> datetime:
    if "dateTime" in raw:
        iso = str(raw["dateTime"]).replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(defaultTz))
        return dt.astimezone(timezone.utc)
    if "date" in raw:
        d = datetime.strptime(str(raw["date"]), "%Y-%m-%d")
        return d.replace(tzinfo=ZoneInfo(defaultTz)).astimezone(timezone.utc)
    raise ScheduleAdapterError("Google Calendar event missing start/end dateTime or date")


def _toUtcIso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


class GoogleOAuthTokenManager:
    """Exchanges GOOGLE_OAUTH_REFRESH_TOKEN strictly in RAM (zero disk writes)."""

    def __init__(
        self,
        *,
        clientId: str,
        clientSecret: str,
        refreshToken: str,
        httpRequest: HttpJsonFn | None = None,
        clock: Callable[[], float] | None = None,
        timeoutSec: float = 15.0,
    ) -> None:
        if not clientId or not clientSecret or not refreshToken:
            raise ValueError("clientId, clientSecret, and refreshToken must be non-empty")
        self._clientId = clientId
        self._clientSecret = clientSecret
        self._refreshToken = refreshToken
        self._httpRequest = httpRequest or _defaultHttpJson
        self._clock = clock or time.monotonic
        self._timeoutSec = timeoutSec
        self._accessToken: str | None = None
        self._expiresAt: float = 0.0

    def getAccessToken(self, *, forceRefresh: bool = False) -> str:
        """Return a valid bearer access token cached strictly in memory."""
        now = self._clock()
        if not forceRefresh and self._accessToken and now < (self._expiresAt - 60.0):
            return self._accessToken

        form = urllib.parse.urlencode(
            {
                "client_id": self._clientId,
                "client_secret": self._clientSecret,
                "refresh_token": self._refreshToken,
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        status, data = self._httpRequest("POST", _TOKEN_URL, headers, form, self._timeoutSec)
        if status >= 400 or "access_token" not in data:
            raise ScheduleAdapterError(f"OAuth token refresh failed with status {status}")

        self._accessToken = str(data["access_token"])
        expiresIn = float(data.get("expires_in", 3600))
        self._expiresAt = now + expiresIn
        return self._accessToken


class GoogleScheduleAdapter(SchedulePort):
    """Google Calendar v3 and Google Tasks v1 adapter implementing SchedulePort."""

    def __init__(
        self,
        tokenManager: GoogleOAuthTokenManager,
        *,
        calendarId: str = "primary",
        taskListId: str = "@default",
        domainTag: str = "personal",
        defaultTz: str = "Asia/Seoul",
        httpRequest: HttpJsonFn | None = None,
        timeoutSec: float = 15.0,
    ) -> None:
        self._tokenManager = tokenManager
        self.calendarId = calendarId
        self.taskListId = taskListId
        self.domainTag = domainTag
        self.defaultTz = defaultTz
        self._httpRequest = httpRequest or _defaultHttpJson
        self._timeoutSec = timeoutSec

    def _callApi(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = self._tokenManager.getAccessToken()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, data = self._httpRequest(method, url, headers, body, self._timeoutSec)
        if status >= 400:
            raise ScheduleAdapterError(f"Google API returned unexpected status {status}")
        return data

    def _eventFromItem(self, item: dict[str, Any]) -> ScheduleEvent:
        return ScheduleEvent(
            externalId=str(item.get("id", "")),
            source=f"google_calendar:{self.calendarId}",
            title=str(item.get("summary", "(No title)")),
            startAt=_parseGoogleDatetime(item["start"], self.defaultTz),
            endAt=_parseGoogleDatetime(item["end"], self.defaultTz),
            domainTag=self.domainTag,
            readOnly=False,
            location=str(item.get("location", "")),
        )

    async def listEvents(
        self, startAt: datetime, endAt: datetime
    ) -> list[ScheduleEvent]:
        """List Calendar v3 events within [startAt, endAt]."""
        calEnc = urllib.parse.quote(self.calendarId, safe="")
        query = urllib.parse.urlencode(
            {
                "timeMin": _toUtcIso(startAt),
                "timeMax": _toUtcIso(endAt),
                "singleEvents": "true",
                "orderBy": "startTime",
            }
        )
        url = f"{_CALENDAR_BASE}/calendars/{calEnc}/events?{query}"
        data = self._callApi("GET", url)
        return [self._eventFromItem(item) for item in data.get("items", [])]

    async def createEvent(self, event: ScheduleEvent) -> ScheduleEvent:
        """Create a mutable Calendar v3 event."""
        calEnc = urllib.parse.quote(self.calendarId, safe="")
        url = f"{_CALENDAR_BASE}/calendars/{calEnc}/events"
        payload: dict[str, Any] = {
            "summary": event.title,
            "start": {"dateTime": _toUtcIso(event.startAt)},
            "end": {"dateTime": _toUtcIso(event.endAt)},
        }
        if event.location:
            payload["location"] = event.location
        created = self._callApi("POST", url, payload)
        return self._eventFromItem(created)

    async def updateEvent(self, event: ScheduleEvent) -> ScheduleEvent:
        """Patch an existing mutable Calendar v3 event."""
        if not event.externalId:
            raise ValueError("externalId is required to update an event")
        calEnc = urllib.parse.quote(self.calendarId, safe="")
        evtEnc = urllib.parse.quote(event.externalId, safe="")
        url = f"{_CALENDAR_BASE}/calendars/{calEnc}/events/{evtEnc}"
        payload: dict[str, Any] = {
            "summary": event.title,
            "start": {"dateTime": _toUtcIso(event.startAt)},
            "end": {"dateTime": _toUtcIso(event.endAt)},
            "location": event.location,
        }
        updated = self._callApi("PATCH", url, payload)
        return self._eventFromItem(updated)

    async def detectConflicts(
        self, startAt: datetime, endAt: datetime
    ) -> list[ScheduleEvent]:
        """Return events overlapping [startAt, endAt]."""
        sUtc = _parseGoogleDatetime({"dateTime": _toUtcIso(startAt)}, self.defaultTz)
        eUtc = _parseGoogleDatetime({"dateTime": _toUtcIso(endAt)}, self.defaultTz)
        events = await self.listEvents(sUtc, eUtc)
        return [ev for ev in events if ev.startAt < eUtc and ev.endAt > sUtc]

    def _taskFromItem(self, item: dict[str, Any]) -> TaskItem:
        dueRaw = item.get("due")
        dueAt: datetime | None = None
        if isinstance(dueRaw, str) and dueRaw.strip():
            dueAt = datetime.fromisoformat(dueRaw.replace("Z", "+00:00")).astimezone(timezone.utc)
        return TaskItem(
            externalId=str(item.get("id", "")),
            title=str(item.get("title", "(Untitled task)")),
            dueAt=dueAt,
            completed=str(item.get("status", "")) == "completed",
            notes=str(item.get("notes", "")),
        )

    async def listTasks(self, includeCompleted: bool = False) -> list[TaskItem]:
        """List tasks from Google Tasks v1."""
        listEnc = urllib.parse.quote(self.taskListId, safe="")
        query = urllib.parse.urlencode(
            {
                "showCompleted": "true" if includeCompleted else "false",
                "showHidden": "false",
            }
        )
        url = f"{_TASKS_BASE}/lists/{listEnc}/tasks?{query}"
        data = self._callApi("GET", url)
        tasks = [self._taskFromItem(item) for item in data.get("items", [])]
        if not includeCompleted:
            tasks = [t for t in tasks if not t.completed]
        return tasks

    async def createTask(self, task: TaskItem) -> TaskItem:
        """Create a task visible in Google Tasks & Gemini."""
        listEnc = urllib.parse.quote(self.taskListId, safe="")
        url = f"{_TASKS_BASE}/lists/{listEnc}/tasks"
        payload: dict[str, Any] = {"title": task.title}
        if task.notes:
            payload["notes"] = task.notes
        if task.dueAt is not None:
            payload["due"] = _toUtcIso(task.dueAt)
        created = self._callApi("POST", url, payload)
        return self._taskFromItem(created)

    async def completeTask(self, externalId: str) -> TaskItem:
        """Mark a Google Task as completed."""
        if not externalId:
            raise ValueError("externalId is required to complete a task")
        listEnc = urllib.parse.quote(self.taskListId, safe="")
        taskEnc = urllib.parse.quote(externalId, safe="")
        url = f"{_TASKS_BASE}/lists/{listEnc}/tasks/{taskEnc}"
        updated = self._callApi(
            "PATCH",
            url,
            {"status": "completed", "completed": _toUtcIso(datetime.now(timezone.utc))},
        )
        res = self._taskFromItem(updated)
        return replace(res, completed=True)
