"""Atomic financial circuit breaker protecting the $17/mo OpenGateway budget."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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

MAX_TOKENS_PER_CALL = 2_000_000


def validateTokenCounts(
    inputTokens: int, cachedTokens: int, outputTokens: int
) -> tuple[int, int, int]:
    """Validate integer token invariants (non-bool, bounded, cached <= input)."""
    for label, val in (
        ("inputTokens", inputTokens),
        ("cachedTokens", cachedTokens),
        ("outputTokens", outputTokens),
    ):
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError(f"{label} must be an integer")
        if val < 0 or val > MAX_TOKENS_PER_CALL:
            raise ValueError(f"{label} out of allowed bounds [0, {MAX_TOKENS_PER_CALL}]: {val}")
    if cachedTokens > inputTokens:
        raise ValueError(
            f"cachedTokens ({cachedTokens}) cannot exceed inputTokens ({inputTokens})"
        )
    return inputTokens, cachedTokens, outputTokens


class BudgetGuard:
    """Enforces daily ($0.50), soft ($10.00), and hard ($15.00) USD spend limits atomically."""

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
        inTok, cacheTok, outTok = validateTokenCounts(inputTokens, cachedTokens, outputTokens)
        pricing = self.getPricing(model)
        nonCachedInput = inTok - cacheTok
        return (
            (nonCachedInput / 1_000_000.0) * pricing.inputPer1M
            + (cacheTok / 1_000_000.0) * pricing.cachedPer1M
            + (outTok / 1_000_000.0) * pricing.outputPer1M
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
        """Validate tokens, compute cost, and append a settled ledger record."""
        inTok, cacheTok, outTok = validateTokenCounts(inputTokens, cachedTokens, outputTokens)
        costUsd = self.estimateCostUsd(
            model,
            inputTokens=inTok,
            cachedTokens=cacheTok,
            outputTokens=outTok,
        )
        return self.store.recordTokenUsage(
            provider=provider,
            model=model,
            tier=tier,
            inputTokens=inTok,
            cachedTokens=cacheTok,
            outputTokens=outTok,
            costUsd=costUsd,
            note=note,
            recordedAt=recordedAt,
            status="SETTLED",
        )

    def _evaluatePolicy(
        self,
        tier: ModelTier,
        model: str,
        dailySpend: float,
        monthlySpend: float,
        reserveCostUsd: float = 0.0,
    ) -> BudgetDecision:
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

        self.getPricing(model)

        if monthlySpend >= self.monthlyHardCapUsd or (monthlySpend + reserveCostUsd) > self.monthlyHardCapUsd:
            return BudgetDecision(
                allowed=False,
                reason=f"Monthly hard circuit breaker reached (${monthlySpend:.4f} >= ${self.monthlyHardCapUsd:.2f})",
                throttled=True,
                dailySpendUsd=dailySpend,
                monthlySpendUsd=monthlySpend,
            )

        if dailySpend >= self.dailyCapUsd or (dailySpend + reserveCostUsd) > self.dailyCapUsd:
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

    def canCall(
        self,
        tier: ModelTier,
        model: str,
        *,
        now: datetime | None = None,
    ) -> BudgetDecision:
        """Read-only budget evaluation."""
        dailySpend, monthlySpend = self.store.getSpendSummary(now=now)
        return self._evaluatePolicy(tier, model, dailySpend, monthlySpend, reserveCostUsd=0.0)

    def reserveAndCheck(
        self,
        tier: ModelTier,
        model: str,
        *,
        provider: str,
        maxEstimatedCostUsd: float = 0.02,
        now: datetime | None = None,
        ttlSeconds: int = 300,
    ) -> tuple[BudgetDecision, int | None]:
        """Atomically check budget and reserve headroom inside BEGIN IMMEDIATE."""
        if maxEstimatedCostUsd < 0:
            raise ValueError("maxEstimatedCostUsd must be non-negative")

        ref = now or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        refUtc = ref.astimezone(timezone.utc)
        nowIso = refUtc.isoformat()
        dayStart = refUtc.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        monthStart = refUtc.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        expIso = (refUtc + timedelta(seconds=ttlSeconds)).isoformat()

        if tier == ModelTier.L0_DETERMINISTIC or tier == ModelTier.L2_AGY_CLI:
            return self.canCall(tier, model, now=refUtc), None

        self.getPricing(model)

        with self.store._lock:
            self.store._conn.execute("BEGIN IMMEDIATE;")
            try:
                self.store._conn.execute(
                    "UPDATE tokenLedger SET status = 'RELEASED', costUsd = 0.0 WHERE status = 'RESERVED' AND expiresAt <= ?",
                    (nowIso,),
                )
                dRow = self.store._conn.execute(
                    """
                    SELECT COALESCE(SUM(costUsd), 0.0) AS total FROM tokenLedger
                    WHERE recordedAt >= ? AND status IN ('SETTLED', 'RESERVED')
                    """,
                    (dayStart,),
                ).fetchone()
                mRow = self.store._conn.execute(
                    """
                    SELECT COALESCE(SUM(costUsd), 0.0) AS total FROM tokenLedger
                    WHERE recordedAt >= ? AND status IN ('SETTLED', 'RESERVED')
                    """,
                    (monthStart,),
                ).fetchone()
                dailySpend = float(dRow["total"]) if dRow else 0.0
                monthlySpend = float(mRow["total"]) if mRow else 0.0

                decision = self._evaluatePolicy(
                    tier, model, dailySpend, monthlySpend, reserveCostUsd=maxEstimatedCostUsd
                )
                if not decision.allowed:
                    self.store._conn.execute("ROLLBACK;")
                    return decision, None

                cur = self.store._conn.execute(
                    """
                    INSERT INTO tokenLedger (
                        recordedAt, provider, model, tier,
                        inputTokens, cachedTokens, outputTokens, costUsd, note, status, expiresAt
                    )
                    VALUES (?, ?, ?, ?, 0, 0, 0, ?, 'reserved', 'RESERVED', ?)
                    """,
                    (nowIso, provider, model, tier.value, maxEstimatedCostUsd, expIso),
                )
                self.store._conn.execute("COMMIT;")
                return decision, int(cur.lastrowid)
            except Exception:
                self.store._conn.execute("ROLLBACK;")
                raise

    def settleReservation(
        self,
        reservationId: int,
        *,
        model: str,
        inputTokens: int,
        cachedTokens: int = 0,
        outputTokens: int = 0,
    ) -> float:
        """Finalize an active RESERVED entry with exact token counts and USD cost."""
        inTok, cacheTok, outTok = validateTokenCounts(inputTokens, cachedTokens, outputTokens)
        actualCost = self.estimateCostUsd(
            model,
            inputTokens=inTok,
            cachedTokens=cacheTok,
            outputTokens=outTok,
        )
        with self.store._lock:
            self.store._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = self.store._conn.execute(
                    """
                    UPDATE tokenLedger
                    SET inputTokens = ?, cachedTokens = ?, outputTokens = ?,
                        costUsd = ?, status = 'SETTLED', note = ''
                    WHERE id = ? AND status = 'RESERVED'
                    """,
                    (inTok, cacheTok, outTok, actualCost, reservationId),
                )
                if cur.rowcount != 1:
                    self.store._conn.execute("ROLLBACK;")
                    raise ValueError(
                        f"Reservation {reservationId} is not active in RESERVED state"
                    )
                self.store._conn.execute("COMMIT;")
            except Exception:
                try:
                    self.store._conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
        return actualCost

    def releaseReservation(self, reservationId: int) -> None:
        """Release a RESERVED entry when an upstream call fails before billing."""
        with self.store._lock:
            self.store._conn.execute("BEGIN IMMEDIATE;")
            try:
                self.store._conn.execute(
                    "UPDATE tokenLedger SET costUsd = 0.0, status = 'RELEASED' WHERE id = ? AND status = 'RESERVED'",
                    (reservationId,),
                )
                self.store._conn.execute("COMMIT;")
            except Exception:
                self.store._conn.execute("ROLLBACK;")
                raise
