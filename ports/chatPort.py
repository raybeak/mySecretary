"""ChatPort protocol defining messaging surface contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol


@dataclass(frozen=True)
class IncomingMessage:
    """Normalized inbound user message from any chat transport."""

    userId: str
    chatId: str
    text: str
    voiceOggPath: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class OutgoingMessage:
    """Normalized outbound message with optional approval buttons."""

    chatId: str
    text: str
    approvalId: str | None = None
    actions: tuple[str, ...] = ()


class ChatPort(Protocol):
    """Port interface for interactive user chat transports (Telegram, CLI, etc.)."""

    async def sendMessage(self, message: OutgoingMessage) -> None:
        """Send a formatted message or approval prompt to the user."""
        ...

    async def startPolling(
        self,
        onMessage: Callable[[IncomingMessage], Awaitable[None]],
    ) -> None:
        """Listen for inbound user events without exposing public inbound ports."""
        ...
