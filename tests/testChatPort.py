"""Unit tests for Unit 2 Telegram ChatPort: allowlist, redaction, L0, and approvals."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from adapters.openGatewayAdapter import BudgetBlockedError
from adapters.telegramAdapter import (
    ApprovalRegistry,
    SecretaryBotHandler,
    TelegramAdapter,
    redactSecrets,
)
from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.models import ModelTier
from core.profileLoader import loadProfileByName
from ports.modelPort import ModelResponse
from ports.schedulePort import ScheduleEvent, TaskItem


def testRedactSecretsScrubsAllTokenShapes() -> None:
    raw = (
        "google=AIzaSyDummyKey123456789012345 "
        "ogw=sk-abcdef12345678901234 "
        "bot=111222333:AAFakeBotTokenExample123456789012 "
        "auth=Bearer supersecrettoken12345 "
        "refresh_token=1//0gFakeRefreshToken"
    )
    scrubbed = redactSecrets(raw)
    assert "AIzaSy" not in scrubbed
    assert "sk-abcdef" not in scrubbed
    assert "111222333:AAFake" not in scrubbed
    assert "supersecrettoken12345" not in scrubbed
    assert "1//0gFakeRefreshToken" not in scrubbed


def testUnauthorizedUserDroppedSilentlyAndForgedCallbackIgnored(tmp_path: Path) -> None:
    sentPayloads: list[dict[str, Any]] = []

    def fakePost(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        sentPayloads.append(payload)
        return {"ok": True}

    adapter = TelegramAdapter(
        botToken="123456:FakeBotTokenForTestsOnly1234567890",
        allowedUserId="100000001",
        apiPost=fakePost,
    )
    adapter.approvals.register("req-1")

    seen: list[str] = []

    async def onMsg(msg: Any) -> None:
        seen.append(msg.text)

    # Unauthorized message dropped silently
    accepted = asyncio.run(
        adapter.processUpdate(
            {"message": {"from": {"id": 999999999}, "chat": {"id": 999999999}, "text": "/today"}},
            onMsg,
        )
    )
    assert accepted is False
    assert seen == []
    assert sentPayloads == []

    # Forged callback_query from unauthorized user must NOT resolve approval
    cbAccepted = asyncio.run(
        adapter.processUpdate(
            {"callback_query": {"id": "cb1", "from": {"id": 999999999}, "data": "approve:req-1"}},
            onMsg,
        )
    )
    assert cbAccepted is False
    assert adapter.approvals.waitForDecision("req-1", timeoutSec=0.05) is False


def testApprovalRegistryFailClosedTimeoutAndAuthorizedApprove() -> None:
    reg = ApprovalRegistry()
    reg.register("t2-fail")
    assert reg.waitForDecision("t2-fail", timeoutSec=0.02) is False

    reg.register("t2-ok")
    t = threading.Thread(target=lambda: reg.resolve("t2-ok", True), daemon=True)
    t.start()
    assert reg.waitForDecision("t2-ok", timeoutSec=1.0) is True


def testL0CommandsNeverInvokeModelAndBudgetBlockedDegradesGracefully(tmp_path: Path) -> None:
    sentTexts: list[str] = []

    class _FakeChat:
        async def sendMessage(self, message: Any) -> None:
            sentTexts.append(redactSecrets(message.text))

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
            return [TaskItem(externalId="t1", title="Sync calendar")]

        async def createTask(self, task: TaskItem) -> TaskItem:
            return TaskItem(externalId="t2", title=task.title)

        async def completeTask(self, externalId: str) -> TaskItem:
            return TaskItem(externalId=externalId, title="Sync calendar", completed=True)

    modelCalls: list[ModelTier] = []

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
            modelCalls.append(tier)
            if tier == ModelTier.L1_OPENGATEWAY:
                raise BudgetBlockedError("Monthly hard circuit breaker reached")
            return ModelResponse(provider="agy-cli", model=model, tier=tier, text="Deep reply")

    profilesDir = Path(__file__).resolve().parent.parent / "profiles"
    profile = loadProfileByName(profilesDir, "personal")

    with MemoryStore(tmp_path / "chat.db") as store:
        store.initSchema()
        guard = BudgetGuard(store)
        handler = SecretaryBotHandler(
            chatPort=_FakeChat(),
            schedulePort=_FakeSchedule(),
            memoryStore=store,
            budgetGuard=guard,
            modelPort=_FakeModel(),
            profile=profile,
        )

        from ports.chatPort import IncomingMessage

        asyncio.run(handler.handleMessage(IncomingMessage(userId="100000001", chatId="100000001", text="/tasks")))
        asyncio.run(handler.handleMessage(IncomingMessage(userId="100000001", chatId="100000001", text="/budget")))
        assert modelCalls == []
        assert "Sync calendar" in sentTexts[0]
        assert "Budget status:" in sentTexts[1]

        # Free text when budget blocked falls back cleanly to L0/deep guidance
        asyncio.run(handler.handleMessage(IncomingMessage(userId="100000001", chatId="100000001", text="Plan my week")))
        assert "Budget limit reached" in sentTexts[2]

        # /deep uses L2_AGY_CLI
        asyncio.run(handler.handleMessage(IncomingMessage(userId="100000001", chatId="100000001", text="/deep review repo")))
        assert sentTexts[3] == "Deep reply"
