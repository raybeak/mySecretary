"""Unit tests for Unit 2 Telegram ChatPort: allowlist, bound approvals, redaction, idempotency."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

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


def testRedactSecretsScrubsPatternsAndRuntimeEnvLiterals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENGATEWAY_API_KEY", "custom-arbitrary-runtime-secret-xyz")
    raw = (
        "google=AIzaSyDummyKey123456789012345 "
        "ogw=sk-abcdef12345678901234 "
        "bot=111222333:AAFakeBotTokenExample123456789012 "
        "auth=Bearer supersecrettoken12345 "
        "refresh_token=1//0gFakeRefreshToken "
        "env=custom-arbitrary-runtime-secret-xyz"
    )
    scrubbed = redactSecrets(raw)
    assert "AIzaSy" not in scrubbed
    assert "sk-abcdef" not in scrubbed
    assert "111222333:AAFake" not in scrubbed
    assert "supersecrettoken12345" not in scrubbed
    assert "1//0gFakeRefreshToken" not in scrubbed
    assert "custom-arbitrary-runtime-secret-xyz" not in scrubbed


def testUnauthorizedUserForgedCallbackAndDuplicateUpdateDropped(tmp_path: Path) -> None:
    sentPayloads: list[dict[str, Any]] = []

    def fakePost(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        sentPayloads.append(payload)
        return {"ok": True}

    with MemoryStore(tmp_path / "tg.db") as store:
        store.initSchema()
        adapter = TelegramAdapter(
            botToken="111222333:FakeBotTokenForTestsOnly1234567890",
            allowedUserId="100000001",
            memoryStore=store,
            apiPost=fakePost,
        )
        adapter.approvals.register(
            "req-1",
            requesterUserId="100000001",
            chatId="100000001",
            toolName="runFixedAction",
            args={"action": "git_diff_stat"},
        )

        seen: list[str] = []

        async def onMsg(msg: Any) -> None:
            seen.append(msg.text)

        # Unauthorized message dropped silently
        accepted = asyncio.run(
            adapter.processUpdate(
                {"update_id": 10, "message": {"from": {"id": 999999999}, "chat": {"id": 999999999}, "text": "/today"}},
                onMsg,
            )
        )
        assert accepted is False
        assert seen == []
        assert sentPayloads == []

        # Forged callback_query from unauthorized user must NOT resolve approval
        cbAccepted = asyncio.run(
            adapter.processUpdate(
                {"update_id": 11, "callback_query": {"id": "cb1", "from": {"id": 999999999}, "data": "approve:req-1"}},
                onMsg,
            )
        )
        assert cbAccepted is False
        assert adapter.approvals.waitForDecision("req-1", timeoutSec=0.02) is False

        # Duplicate update_id replay ignored
        okFirst = asyncio.run(
            adapter.processUpdate(
                {"update_id": 12, "message": {"from": {"id": 100000001}, "chat": {"id": 100000001}, "text": "/tasks"}},
                onMsg,
            )
        )
        okReplay = asyncio.run(
            adapter.processUpdate(
                {"update_id": 12, "message": {"from": {"id": 100000001}, "chat": {"id": 100000001}, "text": "/tasks"}},
                onMsg,
            )
        )
        assert okFirst is True
        assert okReplay is False
        assert seen == ["/tasks"]
        # Failed handler must NOT mark update_id as processed so retry succeeds
        attempts = [0]

        async def flakyHandler(msg: Any) -> None:
            attempts[0] += 1
            if attempts[0] == 1:
                raise RuntimeError("transient error")

        with pytest.raises(RuntimeError, match="transient error"):
            asyncio.run(
                adapter.processUpdate(
                    {"update_id": 13, "message": {"from": {"id": 100000001}, "chat": {"id": 100000001}, "text": "/today"}},
                    flakyHandler,
                )
            )
        assert asyncio.run(
            adapter.processUpdate(
                {"update_id": 13, "message": {"from": {"id": 100000001}, "chat": {"id": 100000001}, "text": "/today"}},
                flakyHandler,
            )
        ) is True
        assert attempts[0] == 2


def testApprovalHandlerWithPollCallbacksResolvesEndToEnd() -> None:
    approvalIds: list[str] = []

    def fakePost(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if url.endswith("/sendMessage"):
            cbData = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            approvalIds.append(cbData.split(":", 1)[1])
            return {"ok": True}
        if url.endswith("/getUpdates"):
            return {
                "ok": True,
                "result": [
                    {
                        "update_id": 55,
                        "callback_query": {
                            "id": "cb-55",
                            "from": {"id": 100000001},
                            "message": {"chat": {"id": 100000001}},
                            "data": f"approve:{approvalIds[-1]}",
                        },
                    }
                ],
            }
        return {"ok": True}

    adapter = TelegramAdapter(
        botToken="111222333:FakeBotTokenForTestsOnly1234567890",
        allowedUserId="100000001",
        apiPost=fakePost,
    )
    handler = adapter.createApprovalHandler(chatId="100000001", timeoutSec=2.0, pollCallbacks=True)
    assert handler("runFixedAction", {"action": "git_diff_stat"}) is True


def testBoundApprovalRegistryRejectsInvalidActionAndArgsMismatch() -> None:
    reg = ApprovalRegistry()

    # Invalid action ignored; single-use verified
    reg.register(
        "t2-bind",
        requesterUserId="100000001",
        chatId="100000001",
        toolName="runFixedAction",
        args={"action": "git_diff_stat"},
    )
    assert reg.resolve("t2-bind", "maybe", actorUserId="100000001", actorChatId="100000001") is False
    assert reg.resolve("t2-bind", "approve", actorUserId="100000001", actorChatId="100000001") is True
    # Replay resolve rejected
    assert reg.resolve("t2-bind", "approve", actorUserId="100000001", actorChatId="100000001") is False
    # Mismatched expectedArgs rejected!
    assert (
        reg.waitForDecision(
            "t2-bind",
            expectedToolName="runFixedAction",
            expectedArgs={"action": "just_check"},
            expectedUserId="100000001",
            timeoutSec=0.05,
        )
        is False
    )

    # Matching binding succeeds
    reg.register(
        "t2-ok",
        requesterUserId="100000001",
        chatId="100000001",
        toolName="runFixedAction",
        args={"action": "git_diff_stat"},
    )
    t = threading.Thread(
        target=lambda: reg.resolve("t2-ok", "approve", actorUserId="100000001", actorChatId="100000001"),
        daemon=True,
    )
    t.start()
    assert (
        reg.waitForDecision(
            "t2-ok",
            expectedToolName="runFixedAction",
            expectedArgs={"action": "git_diff_stat"},
            expectedUserId="100000001",
            timeoutSec=1.0,
        )
        is True
    )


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

        asyncio.run(handler.handleMessage(IncomingMessage(userId="100000001", chatId="100000001", text="Plan my week")))
        assert "Budget limit reached." in sentTexts[2]

        asyncio.run(handler.handleMessage(IncomingMessage(userId="100000001", chatId="100000001", text="/deep review repo")))
        assert sentTexts[3] == "Deep reply"
