"""Unit tests for Unit 1 SchedulePort: Google Calendar/Tasks, ICS feeds, and OAuth PKCE."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from adapters.googleScheduleAdapter import (
    GoogleOAuthTokenManager,
    GoogleScheduleAdapter,
    ScheduleAdapterError,
)
from adapters.icsFeedAdapter import (
    CompositeScheduleService,
    IcsFeedAdapter,
    _resolveAndPinHttpsHost,
    parseIcsEvents,
)
from adapters.oauthBootstrap import (
    buildAuthorizationUrl,
    generatePkcePair,
    verifyOAuthCallbackParams,
)
from core.memoryStore import MemoryStore
from ports.schedulePort import ScheduleEvent, TaskItem


def testInMemoryOAuthTokenCachingZeroDisk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    calls = 0
    nowVal = [1000.0]

    def fakeHttp(
        method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> tuple[int, dict[str, Any]]:
        nonlocal calls
        calls += 1
        assert method == "POST"
        assert "oauth2.googleapis.com/token" in url
        return 200, {"access_token": f"mem-tok-{calls}", "expires_in": 3600}

    mgr = GoogleOAuthTokenManager(
        clientId="cid",
        clientSecret="csec",
        refreshToken="rtok",
        httpRequest=fakeHttp,
        clock=lambda: nowVal[0],
    )
    assert mgr.getAccessToken() == "mem-tok-1"
    assert mgr.getAccessToken() == "mem-tok-1"
    assert calls == 1

    # Advance near expiry -> refreshes in memory
    nowVal[0] += 3550.0
    assert mgr.getAccessToken() == "mem-tok-2"
    assert calls == 2
    assert list(tmp_path.glob("*token*.json")) == []


def testGoogleCalendarAndTasksCrudWithConflicts() -> None:
    nowRef = 100.0

    def fakeHttp(
        method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> tuple[int, dict[str, Any]]:
        if "oauth2.googleapis.com/token" in url:
            return 200, {"access_token": "tok", "expires_in": 3600}
        if "/calendar/v3/" in url and method == "GET":
            return 200, {
                "items": [
                    {
                        "id": "evt-1",
                        "summary": "Robotics Standup",
                        "start": {"dateTime": "2026-11-25T10:00:00+09:00"},
                        "end": {"dateTime": "2026-11-25T11:00:00+09:00"},
                        "location": "Lab 301",
                    }
                ]
            }
        if "/calendar/v3/" in url and method == "POST":
            payload = json.loads((body or b"{}").decode("utf-8"))
            return 200, {
                "id": "evt-new",
                "summary": payload["summary"],
                "start": payload["start"],
                "end": payload["end"],
            }
        if "/tasks/v1/" in url and method == "GET":
            return 200, {
                "items": [
                    {"id": "tsk-1", "title": "Submit lab report", "status": "needsAction"},
                    {"id": "tsk-2", "title": "Done task", "status": "completed"},
                ]
            }
        if "/tasks/v1/" in url and method == "POST":
            payload = json.loads((body or b"{}").decode("utf-8"))
            return 200, {"id": "tsk-new", "title": payload["title"], "status": "needsAction"}
        if "/tasks/v1/" in url and method == "PATCH":
            return 200, {"id": "tsk-1", "title": "Submit lab report", "status": "completed"}
        raise AssertionError(f"Unexpected call: {method} {url}")

    mgr = GoogleOAuthTokenManager(
        clientId="cid",
        clientSecret="csec",
        refreshToken="rtok",
        httpRequest=fakeHttp,
        clock=lambda: nowRef,
    )
    adapter = GoogleScheduleAdapter(mgr, httpRequest=fakeHttp)

    start = datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 11, 25, 5, 0, tzinfo=timezone.utc)
    events = asyncio.run(adapter.listEvents(start, end))
    assert len(events) == 1
    assert events[0].title == "Robotics Standup"
    assert events[0].location == "Lab 301"

    # Overlap check (10:30-11:30 KST == 01:30-02:30 UTC)
    conflicts = asyncio.run(
        adapter.detectConflicts(
            datetime(2026, 11, 25, 1, 30, tzinfo=timezone.utc),
            datetime(2026, 11, 25, 2, 30, tzinfo=timezone.utc),
        )
    )
    assert [c.externalId for c in conflicts] == ["evt-1"]

    created = asyncio.run(
        adapter.createEvent(
            ScheduleEvent(
                externalId="",
                source="google_calendar:primary",
                title="Lunch",
                startAt=datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc),
                endAt=datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc),
                domainTag="personal",
            )
        )
    )
    assert created.externalId == "evt-new"

    openTasks = asyncio.run(adapter.listTasks(includeCompleted=False))
    assert [t.externalId for t in openTasks] == ["tsk-1"]

    newTask = asyncio.run(adapter.createTask(TaskItem(externalId="", title="Buy coffee")))
    assert newTask.externalId == "tsk-new"

    doneTask = asyncio.run(adapter.completeTask("tsk-1"))
    assert doneTask.completed is True


def testIcsParsingSsrfBlockAndCompositeConflicts(tmp_path: Path) -> None:
    # Unfolded line, TZID, UTC, and all-day event
    icsSample = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:cls-101\r\n"
        "SUMMARY:Control Systems \r\n"
        " Lecture\r\n"
        "DTSTART;TZID=Asia/Seoul:20261125T103000\r\n"
        "DTEND;TZID=Asia/Seoul:20261125T120000\r\n"
        "LOCATION:Eng Bldg\\, Rm 204\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:allday-1\r\n"
        "SUMMARY:Exam Day\r\n"
        "DTSTART;VALUE=DATE:20261126\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    parsed = parseIcsEvents(icsSample, source="school_lms", domainTag="school")
    assert len(parsed) == 2
    assert parsed[0].title == "Control Systems Lecture"
    assert parsed[0].location == "Eng Bldg, Rm 204"
    assert parsed[0].readOnly is True
    assert parsed[1].endAt > parsed[1].startAt

    # SSRF rejections for remote ICS URLs
    with pytest.raises(ValueError, match="https://"):
        IcsFeedAdapter(sourceName="bad", feedUrl="file:///etc/passwd")
    with pytest.raises(ValueError, match="https://"):
        IcsFeedAdapter(sourceName="bad2", feedUrl="http://example.com/cal.ics")
    with pytest.raises(ValueError, match="Blocked"):
        IcsFeedAdapter(sourceName="bad3", feedUrl="https://127.0.0.1/cal.ics")
    # DNS rebinding simulation: hostname resolves to private IP 169.254.169.254
    with pytest.raises(ValueError, match="Blocked DNS-resolved non-public IP"):
        _resolveAndPinHttpsHost(
            "https://rebind.example.com/cal.ics",
            resolver=lambda *a, **kw: [(2, 1, 6, "", ("169.254.169.254", 443))],
        )

    icsFile = tmp_path / "school.ics"
    icsFile.write_text(icsSample, encoding="utf-8")

    class _MockPrimary:
        async def listEvents(self, startAt: datetime, endAt: datetime) -> list[ScheduleEvent]:
            return [
                ScheduleEvent(
                    externalId="g1",
                    source="google_calendar:primary",
                    title="Doctor",
                    startAt=datetime(2026, 11, 25, 0, 30, tzinfo=timezone.utc),  # 09:30 KST
                    endAt=datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc),  # 11:00 KST
                    domainTag="personal",
                )
            ]

        async def createEvent(self, event: ScheduleEvent) -> ScheduleEvent:
            return event

        async def detectConflicts(self, startAt: datetime, endAt: datetime) -> list[ScheduleEvent]:
            return []

        async def listTasks(self, includeCompleted: bool = False) -> list[TaskItem]:
            return [TaskItem(externalId="t1", title="Read paper")]

        async def createTask(self, task: TaskItem) -> TaskItem:
            return task

        async def completeTask(self, externalId: str) -> TaskItem:
            return TaskItem(externalId=externalId, title="Read paper", completed=True)

    with MemoryStore(tmp_path / "sched.db") as store:
        store.initSchema()
        feed = IcsFeedAdapter(sourceName="school_lms", localFilePath=icsFile, domainTag="school")
        svc = CompositeScheduleService(_MockPrimary(), [feed], store=store)
        agendaEvents, agendaTasks = asyncio.run(svc.getDailyAgenda(date(2026, 11, 25), "Asia/Seoul"))
        assert [e.externalId for e in agendaEvents] == ["g1", "cls-101"]
        assert [t.externalId for t in agendaTasks] == ["t1"]

        # Conflict across Google + ICS at 10:45-11:15 KST (01:45-02:15 UTC)
        overlaps = asyncio.run(
            svc.detectConflicts(
                datetime(2026, 11, 25, 1, 45, tzinfo=timezone.utc),
                datetime(2026, 11, 25, 2, 15, tzinfo=timezone.utc),
            )
        )
        assert {e.externalId for e in overlaps} == {"g1", "cls-101"}


def testOAuthBootstrapPkceAndStateCsrfGuard() -> None:
    verifier, challenge = generatePkcePair()
    assert len(verifier) >= 43
    assert challenge and "=" not in challenge

    url = buildAuthorizationUrl(
        clientId="client-123",
        redirectUri="http://127.0.0.1:9999/callback",
        state="expected-state",
        codeChallenge=challenge,
    )
    assert "code_challenge_method=S256" in url
    assert "access_type=offline" in url

    assert verifyOAuthCallbackParams("state=expected-state&code=abc123", expectedState="expected-state") == "abc123"
    with pytest.raises(ValueError, match="state mismatch"):
        verifyOAuthCallbackParams("state=evil&code=abc123", expectedState="expected-state")
    with pytest.raises(ScheduleAdapterError if False else RuntimeError, match="access_denied"):
        verifyOAuthCallbackParams("error=access_denied&state=expected-state", expectedState="expected-state")
