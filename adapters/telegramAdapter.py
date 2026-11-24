"""Allowlisted Telegram ChatPort (@kiloybot) with secret redaction and T2 approval."""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from adapters.openGatewayAdapter import BudgetBlockedError
from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.models import EnvProfile, ModelTier
from ports.chatPort import ChatPort, IncomingMessage, OutgoingMessage
from ports.modelPort import ModelPort
from ports.schedulePort import SchedulePort, TaskItem

logger = logging.getLogger(__name__)

TelegramApiPostFn = Callable[[str, dict[str, Any], float], dict[str, Any]]

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bsk-[0-9A-Za-z_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b"), "[REDACTED_BOT_TOKEN]"),
    (re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE), "Bearer [REDACTED]"),
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"-----BEGIN PGP [A-Z0-9 ]+-----[\s\S]*?-----END PGP [A-Z0-9 ]+-----"),
        "[REDACTED_PGP_BLOCK]",
    ),
    (re.compile(r"refresh_token[=:\s]+[^\s&\"']+", re.IGNORECASE), "refresh_token=[REDACTED]"),
)


def redactSecrets(text: str) -> str:
    """Scrub credential patterns before emitting any message over non-E2EE Telegram."""
    scrubbed = text
    for pattern, replacement in _SECRET_PATTERNS:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


def _defaultTelegramPost(url: str, payload: dict[str, Any], timeoutSec: float) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeoutSec) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"Telegram API HTTP {exc.code}: {redactSecrets(detail)}") from exc


class ApprovalRegistry:
    """Thread-safe fail-closed registry for T2 1-Tap inline keyboard approvals."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, threading.Event] = {}
        self._decisions: dict[str, bool] = {}

    def register(self, approvalId: str) -> threading.Event:
        """Create a pending approval slot."""
        ev = threading.Event()
        with self._lock:
            self._pending[approvalId] = ev
        return ev

    def resolve(self, approvalId: str, approved: bool) -> bool:
        """Resolve an active approvalId; returns False if unknown or already expired."""
        with self._lock:
            ev = self._pending.get(approvalId)
            if ev is None:
                return False
            self._decisions[approvalId] = bool(approved)
            ev.set()
            return True

    def waitForDecision(self, approvalId: str, *, timeoutSec: float = 60.0) -> bool:
        """Block until resolved or timeout; fails closed (False) on timeout."""
        with self._lock:
            ev = self._pending.get(approvalId)
        if ev is None:
            return False
        signaled = ev.wait(timeout=timeoutSec)
        with self._lock:
            self._pending.pop(approvalId, None)
            decision = self._decisions.pop(approvalId, False)
        return bool(signaled and decision)


class TelegramAdapter(ChatPort):
    """Outbound HTTPS Long-Polling Telegram Bot adapter (@kiloybot)."""

    def __init__(
        self,
        *,
        botToken: str,
        allowedUserId: str,
        apiPost: TelegramApiPostFn | None = None,
        approvalRegistry: ApprovalRegistry | None = None,
        timeoutSec: float = 35.0,
    ) -> None:
        if not botToken.strip():
            raise ValueError("TELEGRAM_BOT_TOKEN must be non-empty")
        if not allowedUserId.strip().isdigit():
            raise ValueError("ALLOWED_TELEGRAM_USER_ID must be a numeric user ID")
        self._botToken = botToken.strip()
        self.allowedUserId = allowedUserId.strip()
        self._apiPost = apiPost or _defaultTelegramPost
        self.approvals = approvalRegistry or ApprovalRegistry()
        self._timeoutSec = timeoutSec
        self._offset = 0
        self._stopEvent = threading.Event()

    def isAuthorizedUser(self, userId: str | int | None) -> bool:
        """Constant-time allowlist check matching ALLOWED_TELEGRAM_USER_ID."""
        if userId is None:
            return False
        candidate = str(userId).strip()
        if not candidate:
            return False
        return hmac.compare_digest(candidate, self.allowedUserId)

    def _endpoint(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self._botToken}/{method}"

    async def sendMessage(self, message: OutgoingMessage) -> None:
        """Send a redacted message (with optional inline Approve/Deny keyboard)."""
        if not self.isAuthorizedUser(message.chatId):
            raise PermissionError("Refusing to send Telegram message to unauthorized chatId")

        payload: dict[str, Any] = {
            "chat_id": message.chatId,
            "text": redactSecrets(message.text),
        }
        if message.approvalId:
            actions = message.actions or ("Approve", "Deny")
            buttons = [
                {
                    "text": label,
                    "callback_data": f"{label.lower()}:{message.approvalId}",
                }
                for label in actions
            ]
            payload["reply_markup"] = {"inline_keyboard": [buttons]}

        self._apiPost(self._endpoint("sendMessage"), payload, 15.0)

    async def processUpdate(
        self,
        update: dict[str, Any],
        onMessage: Callable[[IncomingMessage], Awaitable[None]],
    ) -> bool:
        """Process one Telegram Update; drops unauthorized users silently."""
        if "callback_query" in update:
            cb = update["callback_query"] or {}
            fromUser = cb.get("from") or {}
            uid = fromUser.get("id")
            if not self.isAuthorizedUser(uid):
                logger.warning("Dropped unauthorized Telegram callback_query")
                return False
            data = str(cb.get("data", ""))
            if ":" in data:
                action, approvalId = data.split(":", 1)
                self.approvals.resolve(approvalId, action.lower() == "approve")
            cbId = cb.get("id")
            if cbId:
                self._apiPost(self._endpoint("answerCallbackQuery"), {"callback_query_id": cbId}, 10.0)
            return True

        msg = update.get("message")
        if not isinstance(msg, dict):
            return False

        fromUser = msg.get("from") or {}
        chat = msg.get("chat") or {}
        uid = fromUser.get("id")
        chatId = chat.get("id")
        if not self.isAuthorizedUser(uid) or not self.isAuthorizedUser(chatId):
            logger.warning("Dropped unauthorized Telegram message")
            return False

        text = str(msg.get("text") or msg.get("caption") or "").strip()
        voice = msg.get("voice") or {}
        voiceFileId = str(voice.get("file_id", "")).strip() or None
        if not text and not voiceFileId:
            return False

        incoming = IncomingMessage(
            userId=str(uid),
            chatId=str(chatId),
            text=text,
            voiceOggPath=voiceFileId,
            metadata={"messageId": str(msg.get("message_id", ""))},
        )
        await onMessage(incoming)
        return True

    def stop(self) -> None:
        """Signal the polling loop to exit cleanly."""
        self._stopEvent.set()

    async def startPolling(
        self,
        onMessage: Callable[[IncomingMessage], Awaitable[None]],
    ) -> None:
        """Poll Telegram getUpdates via outbound HTTPS until stop() is called."""
        while not self._stopEvent.is_set():
            resp = self._apiPost(
                self._endpoint("getUpdates"),
                {"offset": self._offset, "timeout": 25},
                self._timeoutSec,
            )
            for upd in resp.get("result", []):
                updId = int(upd.get("update_id", 0))
                if updId >= self._offset:
                    self._offset = updId + 1
                await self.processUpdate(upd, onMessage)


class SecretaryBotHandler:
    """Routes Telegram commands across L0 ($0), L1 OpenGateway, and L2 agy CLI."""

    def __init__(
        self,
        *,
        chatPort: ChatPort,
        schedulePort: SchedulePort,
        memoryStore: MemoryStore,
        budgetGuard: BudgetGuard,
        modelPort: ModelPort,
        profile: EnvProfile,
    ) -> None:
        self.chatPort = chatPort
        self.schedulePort = schedulePort
        self.memoryStore = memoryStore
        self.budgetGuard = budgetGuard
        self.modelPort = modelPort
        self.profile = profile

    async def handleMessage(self, incoming: IncomingMessage) -> None:
        """Handle an authorized user message and reply via ChatPort."""
        rawText = incoming.text.strip()
        cmd = rawText.split(None, 1)[0].lower() if rawText else ""

        if cmd == "/help":
            await self.chatPort.sendMessage(
                OutgoingMessage(
                    chatId=incoming.chatId,
                    text=(
                        "L0 commands ($0): /today /week /tasks /add <title> /done <id> "
                        "/profile /budget\nL2 (agy CLI): /deep <prompt>"
                    ),
                )
            )
            return

        if cmd == "/budget":
            daily, monthly = self.budgetGuard.store.getSpendSummary()
            await self.chatPort.sendMessage(
                OutgoingMessage(
                    chatId=incoming.chatId,
                    text=(
                        f"Budget status: daily=${daily:.4f}/${self.budgetGuard.dailyCapUsd:.2f}, "
                        f"monthly=${monthly:.4f}/${self.budgetGuard.monthlyHardCapUsd:.2f} "
                        f"(soft=${self.budgetGuard.monthlySoftCapUsd:.2f})"
                    ),
                )
            )
            return

        if cmd == "/profile":
            await self.chatPort.sendMessage(
                OutgoingMessage(
                    chatId=incoming.chatId,
                    text=(
                        f"Profile={self.profile.name} ceiling={self.profile.policyTierCeiling.name} "
                        f"domains={','.join(self.profile.domainTags)}"
                    ),
                )
            )
            return

        if cmd == "/today":
            tz = ZoneInfo(self.profile.timezone)
            nowLocal = datetime.now(timezone.utc).astimezone(tz)
            start = nowLocal.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
            end = start.replace(hour=23, minute=59, second=59)
            events = await self.schedulePort.listEvents(start, end)
            tasks = await self.schedulePort.listTasks(includeCompleted=False)
            evLines = [f"- {ev.title} ({ev.startAt.astimezone(tz).strftime('%H:%M')})" for ev in events]
            tskLines = [f"- [{t.externalId}] {t.title}" for t in tasks]
            reply = (
                f"Today ({nowLocal.date().isoformat()}):\n"
                + ("\n".join(evLines) if evLines else "(no events)")
                + "\nTasks:\n"
                + ("\n".join(tskLines) if tskLines else "(no open tasks)")
            )
            await self.chatPort.sendMessage(OutgoingMessage(chatId=incoming.chatId, text=reply))
            return

        if cmd == "/tasks":
            tasks = await self.schedulePort.listTasks(includeCompleted=False)
            lines = [f"- [{t.externalId}] {t.title}" for t in tasks]
            await self.chatPort.sendMessage(
                OutgoingMessage(
                    chatId=incoming.chatId,
                    text="\n".join(lines) if lines else "No open tasks.",
                )
            )
            return

        if cmd == "/add":
            title = rawText[len("/add") :].strip()
            if not title:
                await self.chatPort.sendMessage(
                    OutgoingMessage(chatId=incoming.chatId, text="Usage: /add <task title>")
                )
                return
            created = await self.schedulePort.createTask(TaskItem(externalId="", title=title))
            await self.chatPort.sendMessage(
                OutgoingMessage(
                    chatId=incoming.chatId,
                    text=f"Task created: [{created.externalId}] {created.title}",
                )
            )
            return

        if cmd == "/done":
            taskId = rawText[len("/done") :].strip()
            if not taskId:
                await self.chatPort.sendMessage(
                    OutgoingMessage(chatId=incoming.chatId, text="Usage: /done <task_id>")
                )
                return
            completed = await self.schedulePort.completeTask(taskId)
            await self.chatPort.sendMessage(
                OutgoingMessage(
                    chatId=incoming.chatId,
                    text=f"Completed task: [{completed.externalId}] {completed.title}",
                )
            )
            return

        domain = self.profile.domainTags[0]
        promptText = rawText or f"[Voice note received: {incoming.voiceOggPath}]"
        self.memoryStore.addEpisode(
            device="android-telegram",
            domainTag=domain,
            role="user",
            content=promptText,
        )

        if cmd == "/deep":
            deepPrompt = rawText[len("/deep") :].strip()
            if not deepPrompt:
                await self.chatPort.sendMessage(
                    OutgoingMessage(chatId=incoming.chatId, text="Usage: /deep <prompt>")
                )
                return
            resp = await self.modelPort.generate(
                deepPrompt,
                tier=ModelTier.L2_AGY_CLI,
                model=f"agy-cli/{self.profile.l2Model}",
            )
            self.memoryStore.addEpisode(
                device="hub",
                domainTag=domain,
                role="assistant",
                content=resp.text,
            )
            await self.chatPort.sendMessage(OutgoingMessage(chatId=incoming.chatId, text=resp.text))
            return

        try:
            resp = await self.modelPort.generate(
                promptText,
                tier=ModelTier.L1_OPENGATEWAY,
                model=self.profile.l1Model,
                systemPrompt="You are Beak's concise cross-device personal secretary.",
            )
            self.memoryStore.addEpisode(
                device="hub",
                domainTag=domain,
                role="assistant",
                content=resp.text,
            )
            replyText = resp.text
        except BudgetBlockedError as exc:
            replyText = f"Budget limit reached ({exc}). Use L0 commands (/today, /tasks, /add, /done, /budget) or /deep."

        await self.chatPort.sendMessage(OutgoingMessage(chatId=incoming.chatId, text=replyText))
