"""Unit tests for Unit 4 ProactiveScheduler (quiet_hours, L0 budget downgrade, conflicts)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from adapters.icsFeedAdapter import CompositeScheduleService
from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.models import ModelTier
from core.proactiveScheduler import ProactiveScheduler, isQuietHours
from core.profileLoader import loadProfileByName
from ports.modelPort import ModelResponse
from ports.schedulePort import ScheduleEvent, TaskItem

PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"


def testQuietHoursOvernightBoundaryKst() -> None:
    personal = loadProfileByName(PROFILES_DIR, "personal")  # quiet 23:00..07:00 Asia/Seoul (+09:00)

    # 23:30 KST == 14:30 UTC -> quiet
    assert isQuietHours(personal, datetime(2026, 11, 24, 14, 30, tzinfo=timezone.utc)) is True
    # 06:59 KST == 21:59 UTC prev day -> quiet
    assert isQuietHours(personal, datetime(2026, 11, 24, 21, 59, tzinfo=timezone.utc)) is True
    # 07:00 KST == 22:00 UTC prev day -> NOT quiet
    assert isQuietHours(personal, datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc)) is False
    # 15:00 KST == 06:00 UTC -> NOT quiet
    assert isQuietHours(personal, datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc)) is False


def testProactiveBriefingSoftThrottleDowngradesToL0AndSuppressesQuietHours(tmp_path: Path) -> None:
    sentTexts: list[str] = []
    llmCalls: list[str] = []

    class _FakeChat:
        async def sendMessage(self, message: Any) -> None:
            sentTexts.append(message.text)

        async def startPolling(self, onMessage: Any) -> None:
            return None

    class _FakeModel:
        async def generate(
            self,
            prompt: str,
            *,
            tier: ModelTier,
            model: str,
            systemPrompt: str = "",
            conversationId: str | None = None,
        ) -> ModelResponse:
            llmCalls.append(model)
            return ModelResponse(provider="opengateway", model=model, tier=tier, text="LLM Summary OK")

    class _FakeSchedule:
        async def listEvents(self, startAt: datetime, endAt: datetime) -> list[ScheduleEvent]:
            return [
                ScheduleEvent(
                    externalId="e1",
                    source="google_calendar:primary",
                    title="Lab Meeting",
                    startAt=datetime(2026, 11, 25, 1, 0, tzinfo=timezone.utc),  # 10:00 KST
                    endAt=datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc),
                    domainTag="personal",
                ),
                ScheduleEvent(
                    externalId="e2",
                    source="school_lms",
                    title="Robotics Seminar",
                    startAt=datetime(2026, 11, 25, 1, 30, tzinfo=timezone.utc),  # 10:30 KST overlap
                    endAt=datetime(2026, 11, 25, 2, 30, tzinfo=timezone.utc),
                    domainTag="school",
                    readOnly=True,
                ),
            ]

        async def createEvent(self, event: ScheduleEvent) -> ScheduleEvent:
            return event

        async def detectConflicts(self, startAt: datetime, endAt: datetime) -> list[ScheduleEvent]:
            return []

        async def listTasks(self, includeCompleted: bool = False) -> list[TaskItem]:
            return [TaskItem(externalId="t1", title="Prep slides")]

        async def createTask(self, task: TaskItem) -> TaskItem:
            return task

        async def completeTask(self, externalId: str) -> TaskItem:
            return TaskItem(externalId=externalId, title="Prep slides", completed=True)

    personal = loadProfileByName(PROFILES_DIR, "personal")
    # 08:00 KST == 2026-11-24 23:00 UTC (outside quiet hours)
    morningUtc = datetime(2026, 11, 24, 23, 0, tzinfo=timezone.utc)
    # 02:00 KST == 2026-11-24 17:00 UTC (inside quiet hours)
    nightUtc = datetime(2026, 11, 24, 17, 0, tzinfo=timezone.utc)

    with MemoryStore(tmp_path / "proactive.db") as store:
        store.initSchema()
        guard = BudgetGuard(store)
        scheduler = ProactiveScheduler(
            profile=personal,
            scheduleService=CompositeScheduleService(_FakeSchedule(), store=store),
            memoryStore=store,
            budgetGuard=guard,
            modelRouter=_FakeModel(),
            chatPort=_FakeChat(),
        )

        # 1. Quiet hours suppresses briefing
        quietRes = asyncio.run(scheduler.runBriefingTick("100000001", nightUtc))
        assert quietRes.sent is False
        assert quietRes.reason == "quiet_hours"

        # 2. Normal morning uses L1 LLM; duplicate tick same day is suppressed
        okRes = asyncio.run(scheduler.runBriefingTick("100000001", morningUtc))
        assert okRes.sent is True
        assert okRes.usedLlm is True
        assert okRes.text == "LLM Summary OK"
        assert len(llmCalls) == 1

        dupRes = asyncio.run(scheduler.runBriefingTick("100000001", morningUtc))
        assert dupRes.sent is False
        assert dupRes.reason == "already_sent_today"

        # 3. Push monthly spend over $10.00 soft throttle -> auto L0 template (0 LLM calls)
        store.recordTokenUsage(
            provider="opengateway",
            model="deepseek/deepseek-v4.1-flash-eco",
            tier=ModelTier.L1_OPENGATEWAY,
            inputTokens=0,
            cachedTokens=0,
            outputTokens=0,
            costUsd=10.50,
            recordedAt=datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc),
        )
        throttledRes = asyncio.run(scheduler.runBriefingTick("100000001", morningUtc, force=True))
        assert throttledRes.sent is True
        assert throttledRes.usedLlm is False
        assert "OVERLAP: Lab Meeting <-> Robotics Seminar" in throttledRes.text
        assert len(llmCalls) == 1  # unchanged

        # 4. Conflict alert detects overlap
        alert = asyncio.run(scheduler.checkUpcomingConflicts("100000001", morningUtc))
        assert alert.sent is True
        assert "Schedule Conflict Alert:" in alert.text


def testBriefingFailureReleasesSlotForRetry(tmp_path: Path) -> None:
    import pytest

    class _FlakyChat:
        def __init__(self) -> None:
            self.fail = True
            self.sent: list[str] = []

        async def sendMessage(self, message: Any) -> None:
            if self.fail:
                raise RuntimeError("telegram temporary 502")
            self.sent.append(message.text)

        async def startPolling(self, onMessage: Any) -> None:
            return None

    class _EmptySchedule:
        async def listEvents(self, startAt: datetime, endAt: datetime) -> list[ScheduleEvent]:
            return []

        async def createEvent(self, event: ScheduleEvent) -> ScheduleEvent:
            return event

        async def detectConflicts(self, startAt: datetime, endAt: datetime) -> list[ScheduleEvent]:
            return []

        async def listTasks(self, includeCompleted: bool = False) -> list[TaskItem]:
            return []

        async def createTask(self, task: TaskItem) -> TaskItem:
            return task

        async def completeTask(self, externalId: str) -> TaskItem:
            return TaskItem(externalId=externalId, title="x", completed=True)

    class _NoModel:
        async def generate(self, *args: Any, **kwargs: Any) -> ModelResponse:
            raise AssertionError("Should not run")

    personal = loadProfileByName(PROFILES_DIR, "personal")
    morningUtc = datetime(2026, 11, 24, 23, 0, tzinfo=timezone.utc)
    chat = _FlakyChat()
    with MemoryStore(tmp_path / "retry.db") as store:
        store.initSchema()
        guard = BudgetGuard(store)
        # Push over $10 so deterministic L0 briefing is used
        store.recordTokenUsage(
            provider="opengateway",
            model="deepseek/deepseek-v4.1-flash-eco",
            tier=ModelTier.L1_OPENGATEWAY,
            inputTokens=0,
            cachedTokens=0,
            outputTokens=0,
            costUsd=10.50,
            recordedAt=datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc),
        )
        sched = ProactiveScheduler(
            profile=personal,
            scheduleService=CompositeScheduleService(_EmptySchedule(), store=store),
            memoryStore=store,
            budgetGuard=guard,
            modelRouter=_NoModel(),
            chatPort=chat,
        )
        with pytest.raises(RuntimeError, match="502"):
            asyncio.run(sched.runBriefingTick("100000001", morningUtc))

        chat.fail = False
        retryRes = asyncio.run(sched.runBriefingTick("100000001", morningUtc))
        assert retryRes.sent is True
        assert len(chat.sent) == 1
