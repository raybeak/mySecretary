"""Unit tests for AGENTS.md prompt loading and injection into L1 chat & briefings."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from adapters.icsFeedAdapter import CompositeScheduleService
from adapters.telegramAdapter import SecretaryBotHandler
from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.models import ModelTier
from core.proactiveScheduler import ProactiveScheduler
from core.profileLoader import loadProfileByName
from core.promptLoader import (
    buildBriefingSystemPrompt,
    buildSecretarySystemPrompt,
    loadAgentsMd,
    resolveAgentsMdPaths,
)
from ports.chatPort import IncomingMessage
from ports.modelPort import ModelResponse
from ports.schedulePort import ScheduleEvent, TaskItem

PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"


def testResolveDeduplicatesAndMergesGlobalAndRepoAgentsMd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MYSECRETARY_AGENTS_MD", raising=False)
    fakeHome = tmp_path / "home"
    fakeRepo = tmp_path / "repo"
    fakeHome.mkdir()
    fakeRepo.mkdir()
    (fakeHome / "AGENTS.md").write_text("GLOBAL_RULE_KOREAN_ONLY", encoding="utf-8")
    (fakeRepo / "AGENTS.md").write_text("REPO_RULE_MYSECRETARY", encoding="utf-8")

    paths = resolveAgentsMdPaths(repoRoot=fakeRepo, homeDir=fakeHome)
    assert len(paths) == 2

    # Same directory should deduplicate to 1 file
    dedup = resolveAgentsMdPaths(repoRoot=fakeHome, homeDir=fakeHome)
    assert len(dedup) == 1

    loaded = loadAgentsMd(repoRoot=fakeRepo, homeDir=fakeHome)
    assert "GLOBAL_RULE_KOREAN_ONLY" in loaded
    assert "REPO_RULE_MYSECRETARY" in loaded


def testEnvOverrideTruncationAndMissingGracefulFallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = tmp_path / "customAgents.md"
    custom.write_text("X" * 500, encoding="utf-8")
    monkeypatch.setenv("MYSECRETARY_AGENTS_MD", str(custom))

    emptyDir = tmp_path / "empty"
    emptyDir.mkdir()
    truncated = loadAgentsMd(repoRoot=emptyDir, homeDir=emptyDir, maxChars=120)
    assert len(truncated) <= 120
    assert truncated.endswith("[TRUNCATED]")

    # Missing everywhere degrades cleanly to empty string
    monkeypatch.delenv("MYSECRETARY_AGENTS_MD", raising=False)
    assert loadAgentsMd(repoRoot=emptyDir, homeDir=emptyDir) == ""


def testSecretaryBotAndBriefingInjectAgentsMdIntoSystemPrompt(tmp_path: Path) -> None:
    capturedSystemPrompts: list[str] = []

    class _FakeChat:
        async def sendMessage(self, message: Any) -> None:
            return None

        async def startPolling(self, onMessage: Any) -> None:
            return None

    class _FakeSchedule:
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
            return TaskItem(externalId=externalId, title="t", completed=True)

    class _CaptureModel:
        async def generate(
            self,
            prompt: str,
            *,
            tier: ModelTier,
            model: str,
            systemPrompt: str = "",
            conversationId: str | None = None,
        ) -> ModelResponse:
            capturedSystemPrompts.append(systemPrompt)
            return ModelResponse(provider="opengateway", model=model, tier=tier, text="ok")

    agentsFile = tmp_path / "AGENTS.md"
    agentsFile.write_text("RULE_SENTINEL: Respond in Korean with semicolons.", encoding="utf-8")

    profile = loadProfileByName(PROFILES_DIR, "personal")
    secPrompt = buildSecretarySystemPrompt(profile, explicitPath=agentsFile, homeDir=tmp_path / "none")
    briefPrompt = buildBriefingSystemPrompt(profile, explicitPath=agentsFile, homeDir=tmp_path / "none")

    with MemoryStore(tmp_path / "prompt.db") as store:
        store.initSchema()
        guard = BudgetGuard(store)
        model = _CaptureModel()

        bot = SecretaryBotHandler(
            chatPort=_FakeChat(),
            schedulePort=_FakeSchedule(),
            memoryStore=store,
            budgetGuard=guard,
            modelPort=model,
            profile=profile,
            systemPrompt=secPrompt,
        )
        asyncio.run(
            bot.handleMessage(IncomingMessage(userId="100000001", chatId="100000001", text="hello"))
        )

        sched = ProactiveScheduler(
            profile=profile,
            scheduleService=CompositeScheduleService(_FakeSchedule(), store=store),
            memoryStore=store,
            budgetGuard=guard,
            modelRouter=model,
            chatPort=_FakeChat(),
            briefingSystemPrompt=briefPrompt,
        )
        morningUtc = datetime(2026, 11, 24, 23, 0, tzinfo=timezone.utc)
        asyncio.run(sched.runBriefingTick("100000001", morningUtc))

    assert len(capturedSystemPrompts) == 2
    assert "RULE_SENTINEL" in capturedSystemPrompts[0]
    assert "RULE_SENTINEL" in capturedSystemPrompts[1]
