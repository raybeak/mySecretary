"""OpenGateway (OpenAI-compatible) L1 model adapter with atomic BudgetGuard reservation."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable

from core.budgetGuard import BudgetGuard
from core.models import ModelTier
from ports.modelPort import ModelResponse

HttpPostJsonFn = Callable[[str, dict[str, str], bytes, float], tuple[int, dict[str, Any]]]


class BudgetBlockedError(RuntimeError):
    """Raised when BudgetGuard denies an API call due to daily or monthly spend caps."""


class OpenGatewayError(RuntimeError):
    """Sanitized error raised when OpenGateway returns an HTTP or network error."""


def _defaultPostJson(
    url: str, headers: dict[str, str], body: bytes, timeoutSec: float
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeoutSec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return int(resp.status), data
    except urllib.error.HTTPError as exc:
        raise OpenGatewayError(f"OpenGateway HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise OpenGatewayError(f"OpenGateway network error: {exc.reason}") from exc


class OpenGatewayAdapter:
    """Calls OpenGateway low-cost models with atomic reserve-and-settle accounting."""

    def __init__(
        self,
        *,
        apiKey: str,
        budgetGuard: BudgetGuard,
        baseUrl: str = "https://apis.opengateway.ai/v1",
        httpPost: HttpPostJsonFn | None = None,
        timeoutSec: float = 30.0,
        reservationHeadroomUsd: float = 0.02,
    ) -> None:
        if not apiKey.strip():
            raise ValueError("OPENGATEWAY_API_KEY must be non-empty")
        self._apiKey = apiKey.strip()
        self.budgetGuard = budgetGuard
        self.baseUrl = baseUrl.rstrip("/")
        self._httpPost = httpPost or _defaultPostJson
        self._timeoutSec = timeoutSec
        self._reservationHeadroomUsd = reservationHeadroomUsd

    async def generate(
        self,
        prompt: str,
        *,
        model: str,
        systemPrompt: str = "",
        maxTokens: int = 800,
    ) -> ModelResponse:
        """Invoke OpenGateway /chat/completions atomically reserving worst-case cost first."""
        worstInputTokens = max(256, len(systemPrompt) + len(prompt))
        worstCaseCost = max(
            self._reservationHeadroomUsd,
            self.budgetGuard.estimateCostUsd(
                model,
                inputTokens=worstInputTokens,
                cachedTokens=0,
                outputTokens=maxTokens,
            ),
        )
        decision, reservationId = self.budgetGuard.reserveAndCheck(
            ModelTier.L1_OPENGATEWAY,
            model,
            provider="opengateway",
            maxEstimatedCostUsd=worstCaseCost,
        )
        if not decision.allowed:
            raise BudgetBlockedError(decision.reason)

        messages: list[dict[str, str]] = []
        if systemPrompt.strip():
            messages.append({"role": "system", "content": systemPrompt.strip()})
        messages.append({"role": "user", "content": prompt})

        payload = json.dumps(
            {
                "model": model,
                "messages": messages,
                "max_tokens": maxTokens,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._apiKey}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        try:
            status, resp = self._httpPost(
                f"{self.baseUrl}/chat/completions", headers, payload, self._timeoutSec
            )
            if status >= 400:
                raise OpenGatewayError(f"OpenGateway returned status {status}")
        except Exception:
            if reservationId is not None:
                self.budgetGuard.releaseReservation(reservationId)
            raise

        choices = resp.get("choices") or []
        text = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            text = str(msg.get("content", ""))

        usage = resp.get("usage") or {}
        inputTokens = int(usage.get("prompt_tokens", 0))
        outputTokens = int(usage.get("completion_tokens", 0))
        details = usage.get("prompt_tokens_details") or {}
        cachedTokens = min(
            int(details.get("cached_tokens", usage.get("cached_tokens", 0))),
            inputTokens,
        )

        if reservationId is not None:
            actualCost = self.budgetGuard.settleReservation(
                reservationId,
                model=model,
                inputTokens=inputTokens,
                cachedTokens=cachedTokens,
                outputTokens=outputTokens,
            )
        else:
            actualCost = self.budgetGuard.recordUsage(
                provider="opengateway",
                model=model,
                tier=ModelTier.L1_OPENGATEWAY,
                inputTokens=inputTokens,
                cachedTokens=cachedTokens,
                outputTokens=outputTokens,
            ).costUsd

        return ModelResponse(
            provider="opengateway",
            model=model,
            tier=ModelTier.L1_OPENGATEWAY,
            text=text,
            inputTokens=inputTokens,
            cachedTokens=cachedTokens,
            outputTokens=outputTokens,
            costUsd=actualCost,
        )
