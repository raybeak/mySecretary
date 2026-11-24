"""ModelPort protocol for budget-gated LLM inference."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from core.models import ModelTier


@dataclass(frozen=True)
class ModelResponse:
    """Normalized LLM completion result with token accounting."""

    provider: str
    model: str
    tier: ModelTier
    text: str
    inputTokens: int = 0
    cachedTokens: int = 0
    outputTokens: int = 0
    costUsd: float = 0.0


class ModelPort(Protocol):
    """Port interface for L1 OpenGateway and L2 agy CLI model execution."""

    async def generate(
        self,
        prompt: str,
        *,
        tier: ModelTier,
        model: str,
        systemPrompt: str = "",
        conversationId: str | None = None,
    ) -> ModelResponse:
        """Execute a model call subject to BudgetGuard verification."""
        ...
