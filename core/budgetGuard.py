"""Hard financial circuit breaker protecting the $17/mo OpenGateway budget."""

from __future__ import annotations

from datetime import datetime
from types import MappingProxyType

from core.memoryStore import MemoryStore
from core.models import BudgetDecision, ModelPricing, ModelTier, TokenUsageRecord

# Verified pricing in USD per 1M tokens (~/.pi/agent/models.json & Google AI Studio docs).
DEFAULT_PRICING: MappingProxyType[str, ModelPricing] = MappingProxyType(
    {
        "deepseek/deepseek-v4.1-flash-eco": ModelPricing(
            inputPer1M=0.03, cachedPer1M=0.0006, outputPer1M=0.12
        ),
        "deepseek/deepseek-v4.1-flash-ultrafast": ModelPricing(
            inputPer1M=0.09, cachedPer1M=0.0018, outputPer1M=0.36
        ),
        "z-ai/glm-5.3-flash-ultrafast": ModelPricing(
            inputPer1M=0.045, cachedPer1M=0.009, outputPer1M=0.15
        ),
        # Conservative local caps for Sionic models until exact provider rates are pinned.
        "sionic-ai/jev-omni": ModelPricing(
            inputPer1M=0.10, cachedPer1M=0.01, outputPer1M=0.40
        ),
        "sionic-ai/decider-4b": ModelPricing(
            inputPer1M=0.05, cachedPer1M=0.005, outputPer1M=0.15
        ),
        "gemini-4-hydrogen": ModelPricing(
            inputPer1M=1.50, cachedPer1M=0.075, outputPer1M=7.50
        ),
        "gemini-4-neon": ModelPricing(
            inputPer1M=3.00, cachedPer1M=0.15, outputPer1M=15.00
        ),
    }
)

ECO_OPENGATEWAY_MODELS: frozenset[str] = frozenset(
    {
        "deepseek/deepseek-v4.1-flash-eco",
        "z-ai/glm-5.3-flash-ultrafast",
        "sionic-ai/decider-4b",
    }
)


class BudgetGuard:
    """Enforces daily ($0.50), soft ($10.00), and hard ($15.00) USD spend limits."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        dailyCapUsd: float = 0.50,
        monthlySoftCapUsd: float = 10.00,
        monthlyHardCapUsd: float = 15.00,
        pricingOverrides: dict[str, ModelPricing] | None = None,
    ) -> None:
        if not (0.0 < dailyCapUsd <= monthlySoftCapUsd <= monthlyHardCapUsd):
            raise ValueError("Caps must satisfy 0 < daily <= monthlySoft <= monthlyHard")
        self.store = store
        self.dailyCapUsd = dailyCapUsd
        self.monthlySoftCapUsd = monthlySoftCapUsd
        self.monthlyHardCapUsd = monthlyHardCapUsd
        self._pricing: dict[str, ModelPricing] = dict(DEFAULT_PRICING)
        if pricingOverrides:
            self._pricing.update(pricingOverrides)

    @staticmethod
    def isAgySubscriptionModel(model: str) -> bool:
        """Return True if the model executes on the fixed-plan agy CLI subscription."""
        return model.startswith("agy-cli/")

    def getPricing(self, model: str) -> ModelPricing:
        """Return pricing for `model`; fail closed on unknown paid models."""
        if self.isAgySubscriptionModel(model):
            return ModelPricing(inputPer1M=0.0, cachedPer1M=0.0, outputPer1M=0.0)
        if model not in self._pricing:
            raise ValueError(f"Unregistered paid model '{model}' blocked by fail-closed policy")
        return self._pricing[model]

    def estimateCostUsd(
        self,
        model: str,
        *,
        inputTokens: int,
        cachedTokens: int = 0,
        outputTokens: int = 0,
    ) -> float:
        """Compute exact USD cost for a single call."""
        if inputTokens < 0 or cachedTokens < 0 or outputTokens < 0:
            raise ValueError("Token counts must be non-negative")
        pricing = self.getPricing(model)
        nonCachedInput = max(0, inputTokens - cachedTokens)
        return (
            (nonCachedInput / 1_000_000.0) * pricing.inputPer1M
            + (cachedTokens / 1_000_000.0) * pricing.cachedPer1M
            + (outputTokens / 1_000_000.0) * pricing.outputPer1M
        )

    def recordUsage(
        self,
        *,
        provider: str,
        model: str,
        tier: ModelTier,
        inputTokens: int,
        cachedTokens: int = 0,
        outputTokens: int = 0,
        note: str = "",
        recordedAt: datetime | None = None,
    ) -> TokenUsageRecord:
        """Compute cost and append a ledger record."""
        costUsd = self.estimateCostUsd(
            model,
            inputTokens=inputTokens,
            cachedTokens=cachedTokens,
            outputTokens=outputTokens,
        )
        return self.store.recordTokenUsage(
            provider=provider,
            model=model,
            tier=tier,
            inputTokens=inputTokens,
            cachedTokens=cachedTokens,
            outputTokens=outputTokens,
            costUsd=costUsd,
            note=note,
            recordedAt=recordedAt,
        )

    def canCall(
        self,
        tier: ModelTier,
        model: str,
        *,
        now: datetime | None = None,
    ) -> BudgetDecision:
        """Evaluate whether a model invocation is permitted under active budget caps."""
        dailySpend, monthlySpend = self.store.getSpendSummary(now=now)

        if tier == ModelTier.L0_DETERMINISTIC:
            return BudgetDecision(
                allowed=True,
                reason="L0 deterministic path ($0)",
                throttled=False,
                dailySpendUsd=dailySpend,
                monthlySpendUsd=monthlySpend,
            )

        if tier == ModelTier.L2_AGY_CLI or self.isAgySubscriptionModel(model):
            if not self.isAgySubscriptionModel(model):
                return BudgetDecision(
                    allowed=False,
                    reason="L2_AGY_CLI requires 'agy-cli/<model>' identifier",
                    throttled=False,
                    dailySpendUsd=dailySpend,
                    monthlySpendUsd=monthlySpend,
                )
            return BudgetDecision(
                allowed=True,
                reason="AGY CLI subscription track ($0 variable API cost)",
                throttled=monthlySpend >= self.monthlySoftCapUsd,
                dailySpendUsd=dailySpend,
                monthlySpendUsd=monthlySpend,
            )

        # Validate pricing before permitting any paid API request (fail closed).
        self.getPricing(model)

        if monthlySpend >= self.monthlyHardCapUsd:
            return BudgetDecision(
                allowed=False,
                reason=f"Monthly hard circuit breaker reached (${monthlySpend:.4f} >= ${self.monthlyHardCapUsd:.2f})",
                throttled=True,
                dailySpendUsd=dailySpend,
                monthlySpendUsd=monthlySpend,
            )

        if dailySpend >= self.dailyCapUsd:
            return BudgetDecision(
                allowed=False,
                reason=f"Daily spend cap reached (${dailySpend:.4f} >= ${self.dailyCapUsd:.2f})",
                throttled=True,
                dailySpendUsd=dailySpend,
                monthlySpendUsd=monthlySpend,
            )

        if monthlySpend >= self.monthlySoftCapUsd:
            if tier == ModelTier.L2_GEMINI_API or model not in ECO_OPENGATEWAY_MODELS:
                return BudgetDecision(
                    allowed=False,
                    reason=(
                        f"Monthly soft throttle (${monthlySpend:.4f} >= ${self.monthlySoftCapUsd:.2f}) "
                        f"blocks '{model}'; use eco OpenGateway or agy-cli"
                    ),
                    throttled=True,
                    dailySpendUsd=dailySpend,
                    monthlySpendUsd=monthlySpend,
                )
            return BudgetDecision(
                allowed=True,
                reason="Allowed under monthly soft throttle (eco model)",
                throttled=True,
                dailySpendUsd=dailySpend,
                monthlySpendUsd=monthlySpend,
            )

        return BudgetDecision(
            allowed=True,
            reason="Within daily and monthly budget caps",
            throttled=False,
            dailySpendUsd=dailySpend,
            monthlySpendUsd=monthlySpend,
        )
