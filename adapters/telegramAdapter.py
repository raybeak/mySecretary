"""Allowlisted Telegram ChatPort (@kiloybot) with bound T2 approvals and resilient polling."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from adapters.agyCliAdapter import AgyCliError
from adapters.openGatewayAdapter import BudgetBlockedError, OpenGatewayError
from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.models import EnvProfile, ModelTier
from core.promptLoader import buildSecretarySystemPrompt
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

_RUNTIME_SECRET_ENV_KEYS = (
    "OPENGATEWAY_API_KEY",
    "EXAONE_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "GOOGLE_OAUTH_DESKTOP_AI_ID_PASSWRD",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "GOOGLE_OAUTH_REFRESH_TOKEN",
    "GEMINI_API_KEY",
    "SPOKE_AUTH_TOKEN",
)


def collectRuntimeSecrets() -> tuple[str, ...]:
    """Collect active secret values (>= 8 chars) from environment for literal scrubbing."""
    vals: list[str] = []
    for key in _RUNTIME_SECRET_ENV_KEYS:
        val = os.environ.get(key, "").strip()
        if len(val) >= 8:
            vals.append(val)
    return tuple(vals)


def redactSecrets(text: str, *, extraSecrets: Iterable[str] = ()) -> str:
    """Scrub known credential patterns and active runtime secret strings."""
    scrubbed = text
    for secret in (*collectRuntimeSecrets(), *extraSecrets):
        if secret and len(secret) >= 8 and secret in scrubbed:
            scrubbed = scrubbed.replace(secret, "[REDACTED_SECRET]")
    for pattern, replacement in _SECRET_PATTERNS:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


def computeArgsDigest(toolName: str, args: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest binding an approval to exact toolName + arguments."""
    canonical = json.dumps({"tool": toolName, "args": args}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class ApprovalRequest:
    """One-time T2 approval record bound to requester, chat, tool, and argsDigest."""

    approvalId: str
    requesterUserId: str
    chatId: str
    toolName: str
    argsDigest: str
    expiresAtMono: float
    event: threading.Event
    approved: bool | None = None


class ApprovalRegistry:
    """Thread-safe fail-closed registry with strict binding and single-use consumption."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._pending: dict[str, ApprovalRequest] = {}

    def register(
        self,
        approvalId: str,
        *,
        requesterUserId: str = "",
        chatId: str = "",
        toolName: str = "",
        args: dict[str, Any] | None = None,
        ttlSec: float = 120.0,
    ) -> ApprovalRequest:
        """Register a bound one-time approval request."""
        digest = computeArgsDigest(toolName, args or {})
        req = ApprovalRequest(
            approvalId=approvalId,
            requesterUserId=requesterUserId,
            chatId=chatId,
            toolName=toolName,
            argsDigest=digest,
            expiresAtMono=self._clock() + ttlSec,
            event=threading.Event(),
        )
        with self._lock:
            self._pending[approvalId] = req
        return req

    def resolve(
        self,
        approvalId: str,
        action: str,
        *,
        actorUserId: str = "",
        actorChatId: str = "",
    ) -> bool:
        """Resolve an active approval iff action is approve/deny, unexpired, and owner matches."""
        act = action.strip().lower()
        if act not in {"approve", "deny"}:
            return False

        now = self._clock()
        with self._lock:
            req = self._pending.get(approvalId)
            if req is None or req.approved is not None:
                return False
            if now > req.expiresAtMono:
                self._pending.pop(approvalId, None)
                return False
            if req.requesterUserId and not hmac.compare_digest(actorUserId, req.requesterUserId):
                return False
            if req.chatId and actorChatId and not hmac.compare_digest(actorChatId, req.chatId):
                return False
            req.approved = act == "approve"
            req.event.set()
            return True

    def waitForDecision(
        self,
        approvalId: str,
        *,
        expectedToolName: str = "",
        expectedArgs: dict[str, Any] | None = None,
        expectedUserId: str = "",
        timeoutSec: float = 60.0,
    ) -> bool:
        """Block until resolved or timeout; atomically consumes decision and verifies binding."""
        with self._lock:
            req = self._pending.get(approvalId)
        if req is None:
            return False

        signaled = req.event.wait(timeout=timeoutSec)
        with self._lock:
            consumed = self._pending.pop(approvalId, None)
        if not signaled or consumed is None or consumed.approved is not True:
            return False
        if self._clock() > consumed.expiresAtMono:
            return False
        if expectedUserId and consumed.requesterUserId != expectedUserId:
            return False
        if expectedToolName:
            expectedDigest = computeArgsDigest(expectedToolName, expectedArgs or {})
            if not hmac.compare_digest(consumed.argsDigest, expectedDigest):
                return False
        return True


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
        raise RuntimeError(f"Telegram API HTTP {exc.code}") from exc


class TelegramAdapter(ChatPort):
    """Outbound HTTPS Long-Polling Telegram Bot adapter (@kiloybot)."""

    def __init__(
        self,
        *,
        botToken: str,
        allowedUserId: str,
        memoryStore: MemoryStore | None = None,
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
        self.memoryStore = memoryStore
        self._apiPost = apiPost or _defaultTelegramPost
        self.approvals = approvalRegistry or ApprovalRegistry()
        self._timeoutSec = timeoutSec
        self._offset = self._loadInitialOffset()
        self._stopEvent = threading.Event()

    def _loadInitialOffset(self) -> int:
        if self.memoryStore is None:
            return 0
        raw = self.memoryStore.getBotState("telegram_offset")
        if raw and raw.isdigit():
            return int(raw)
        return 0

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
            "text": redactSecrets(message.text, extraSecrets=(self._botToken,)),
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

    def createApprovalHandler(
        self,
        *,
        chatId: str,
        timeoutSec: float = 60.0,
        pollCallbacks: bool = False,
    ) -> Callable[[str, dict[str, Any]], bool]:
        """Build a bound T2 approval callback for SpokePolicyEngine."""

        def _pollCallbacksOnce() -> None:
            resp = self._apiPost(
                self._endpoint("getUpdates"),
                {"offset": self._offset, "timeout": 2, "allowed_updates": ["callback_query"]},
                5.0,
            )
            for upd in resp.get("result", []):
                updId = int(upd.get("update_id", 0))
                cb = upd.get("callback_query")
                if isinstance(cb, dict):
                    fromUser = cb.get("from") or {}
                    uid = fromUser.get("id")
                    cbChatId = ((cb.get("message") or {}).get("chat") or {}).get("id")
                    if self.isAuthorizedUser(uid) and (
                        cbChatId is None or self.isAuthorizedUser(cbChatId)
                    ):
                        data = str(cb.get("data", ""))
                        if ":" in data:
                            action, targetId = data.split(":", 1)
                            self.approvals.resolve(
                                targetId,
                                action,
                                actorUserId=str(uid),
                                actorChatId=str(cbChatId) if cbChatId is not None else "",
                            )
                        cbId = cb.get("id")
                        if cbId:
                            self._apiPost(
                                self._endpoint("answerCallbackQuery"),
                                {"callback_query_id": cbId},
                                5.0,
                            )
                if updId >= self._offset:
                    self._offset = updId + 1
                    if self.memoryStore is not None:
                        self.memoryStore.setBotState("telegram_offset", str(self._offset))

        def _requestApproval(toolName: str, args: dict[str, Any]) -> bool:
            approvalId = secrets.token_urlsafe(12)
            self.approvals.register(
                approvalId,
                requesterUserId=self.allowedUserId,
                chatId=chatId,
                toolName=toolName,
                args=args,
                ttlSec=timeoutSec,
            )
            prompt = f"T2 Approval Required\nTool: {toolName}\nArgs: {json.dumps(args, sort_keys=True)}"
            self._apiPost(
                self._endpoint("sendMessage"),
                {
                    "chat_id": chatId,
                    "text": redactSecrets(prompt, extraSecrets=(self._botToken,)),
                    "reply_markup": {
                        "inline_keyboard": [
                            [
                                {"text": "Approve", "callback_data": f"approve:{approvalId}"},
                                {"text": "Deny", "callback_data": f"deny:{approvalId}"},
                            ]
                        ]
                    },
                },
                15.0,
            )
            if not pollCallbacks:
                return self.approvals.waitForDecision(
                    approvalId,
                    expectedToolName=toolName,
                    expectedArgs=args,
                    expectedUserId=self.allowedUserId,
                    timeoutSec=timeoutSec,
                )

            deadline = time.monotonic() + timeoutSec
            while time.monotonic() < deadline:
                try:
                    _pollCallbacksOnce()
                except Exception as exc:
                    logger.warning(
                        "Approval callback poll error: %s",
                        redactSecrets(str(exc), extraSecrets=(self._botToken,)),
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if self.approvals.waitForDecision(
                    approvalId,
                    expectedToolName=toolName,
                    expectedArgs=args,
                    expectedUserId=self.allowedUserId,
                    timeoutSec=min(0.2, remaining),
                ):
                    return True
                # If already resolved False (denied), _pending no longer has approvalId.
                with self.approvals._lock:
                    if approvalId not in self.approvals._pending:
                        return False
            return False

        return _requestApproval

    async def processUpdate(
        self,
        update: dict[str, Any],
        onMessage: Callable[[IncomingMessage], Awaitable[None]],
    ) -> bool:
        """Process one Telegram Update idempotently; marks processed ONLY on completion."""
        updId = update.get("update_id")
        if isinstance(updId, int) and self.memoryStore is not None:
            if self.memoryStore.isUpdateProcessed(updId):
                return False

        if "callback_query" in update:
            cb = update["callback_query"] or {}
            fromUser = cb.get("from") or {}
            uid = fromUser.get("id")
            cbChatId = ((cb.get("message") or {}).get("chat") or {}).get("id")
            if not self.isAuthorizedUser(uid):
                logger.warning("Dropped unauthorized Telegram callback_query")
                if isinstance(updId, int) and self.memoryStore is not None:
                    self.memoryStore.markUpdateProcessed(updId)
                return False
            if cbChatId is not None and not self.isAuthorizedUser(cbChatId):
                logger.warning("Dropped Telegram callback_query from unauthorized chat")
                if isinstance(updId, int) and self.memoryStore is not None:
                    self.memoryStore.markUpdateProcessed(updId)
                return False

            data = str(cb.get("data", ""))
            if ":" in data:
                action, approvalId = data.split(":", 1)
                self.approvals.resolve(
                    approvalId,
                    action,
                    actorUserId=str(uid),
                    actorChatId=str(cbChatId) if cbChatId is not None else "",
                )
            cbId = cb.get("id")
            if cbId:
                self._apiPost(
                    self._endpoint("answerCallbackQuery"),
                    {"callback_query_id": cbId},
                    10.0,
                )
            if isinstance(updId, int) and self.memoryStore is not None:
                self.memoryStore.markUpdateProcessed(updId)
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
            if isinstance(updId, int) and self.memoryStore is not None:
                self.memoryStore.markUpdateProcessed(updId)
            return False

        text = str(msg.get("text") or msg.get("caption") or "").strip()
        voice = msg.get("voice") or {}
        voiceFileId = str(voice.get("file_id", "")).strip() or None
        if not text and not voiceFileId:
            if isinstance(updId, int) and self.memoryStore is not None:
                self.memoryStore.markUpdateProcessed(updId)
            return False

        incoming = IncomingMessage(
            userId=str(uid),
            chatId=str(chatId),
            text=text,
            voiceOggPath=voiceFileId,
            metadata={"messageId": str(msg.get("message_id", ""))},
        )
        await onMessage(incoming)
        if isinstance(updId, int) and self.memoryStore is not None:
            self.memoryStore.markUpdateProcessed(updId)
        return True

    def stop(self) -> None:
        """Signal the polling loop to exit cleanly."""
        self._stopEvent.set()

    async def startPolling(
        self,
        onMessage: Callable[[IncomingMessage], Awaitable[None]],
    ) -> None:
        """Poll Telegram getUpdates resiliently; never advances offset past failed updates."""
        backoffSec = 1.0
        while not self._stopEvent.is_set():
            try:
                resp = self._apiPost(
                    self._endpoint("getUpdates"),
                    {"offset": self._offset, "timeout": 25},
                    self._timeoutSec,
                )
                backoffSec = 1.0
            except Exception as exc:
                logger.warning("Telegram polling error: %s", redactSecrets(str(exc), extraSecrets=(self._botToken,)))
                await asyncio.sleep(backoffSec)
                backoffSec = min(backoffSec * 2.0, 30.0)
                continue

            for upd in resp.get("result", []):
                updId = int(upd.get("update_id", 0))
                try:
                    await self.processUpdate(upd, onMessage)
                except Exception as exc:
                    logger.warning(
                        "Failed handling update %s: %s",
                        updId,
                        redactSecrets(str(exc), extraSecrets=(self._botToken,)),
                    )
                    await asyncio.sleep(backoffSec)
                    backoffSec = min(backoffSec * 2.0, 30.0)
                    break
                if updId >= self._offset:
                    self._offset = updId + 1
                    if self.memoryStore is not None:
                        self.memoryStore.setBotState("telegram_offset", str(self._offset))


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
        systemPrompt: str | None = None,
    ) -> None:
        self.chatPort = chatPort
        self.schedulePort = schedulePort
        self.memoryStore = memoryStore
        self.budgetGuard = budgetGuard
        self.modelPort = modelPort
        self.profile = profile
        self.systemPrompt = (
            systemPrompt
            if systemPrompt is not None
            else buildSecretarySystemPrompt(profile)
        )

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
            try:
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
                replyDeep = resp.text
            except AgyCliError:
                replyDeep = "agy CLI execution failed; check host logs."
            except RuntimeError:
                replyDeep = "L2 (/deep) is disabled on this Cloud Hub (COA 5C). Use local Laptop/Desktop agy CLI or L1 chat."
            await self.chatPort.sendMessage(OutgoingMessage(chatId=incoming.chatId, text=replyDeep))
            return

        try:
            resp = await self.modelPort.generate(
                promptText,
                tier=ModelTier.L1_OPENGATEWAY,
                model=self.profile.l1Model,
                systemPrompt=self.systemPrompt,
            )
            self.memoryStore.addEpisode(
                device="hub",
                domainTag=domain,
                role="assistant",
                content=resp.text,
            )
            replyText = resp.text
        except BudgetBlockedError:
            replyText = "Budget limit reached. Use L0 commands (/today, /tasks, /add, /done, /budget) or /deep."
        except OpenGatewayError:
            replyText = "OpenGateway upstream request failed; check host logs or use L0 commands (/today, /tasks, /budget)."

        await self.chatPort.sendMessage(OutgoingMessage(chatId=incoming.chatId, text=replyText))
