"""Unit tests for BudgetGuard caps, atomic reservation, and token count invariants."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.models import ModelTier


def testOpenGatewayPricingAndTokenValidation(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "budget.db") as store:
        store.initSchema()
        guard = BudgetGuard(store)

        cost = guard.estimateCostUsd(
            "deepseek/deepseek-v4.1-flash-eco",
            inputTokens=2_000_000,
            cachedTokens=1_000_000,
            outputTokens=1_000_000,
        )
        assert cost == pytest.approx(0.03 + 0.0006 + 0.12, rel=1e-9)

        with pytest.raises(ValueError, match="Unregistered paid model"):
            guard.canCall(ModelTier.L1_OPENGATEWAY, "unknown/expensive-model")

        # Reject cachedTokens > inputTokens, negative tokens, and booleans
        with pytest.raises(ValueError, match="cannot exceed inputTokens"):
            guard.estimateCostUsd(
                "deepseek/deepseek-v4.1-flash-eco",
                inputTokens=100,
                cachedTokens=200,
                outputTokens=10,
            )
        with pytest.raises(ValueError, match="must be an integer"):
            guard.estimateCostUsd(
                "deepseek/deepseek-v4.1-flash-eco",
                inputTokens=True,  # type: ignore[arg-type]
                cachedTokens=0,
                outputTokens=10,
            )
        with pytest.raises(ValueError, match="out of allowed bounds"):
            guard.estimateCostUsd(
                "deepseek/deepseek-v4.1-flash-eco",
                inputTokens=-5,
                cachedTokens=0,
                outputTokens=10,
            )


def testAtomicReservationBlocksConcurrentCapBypassAndReleasesOnError(tmp_path: Path) -> None:
    now = datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc)
    with MemoryStore(tmp_path / "reserve.db") as store:
        store.initSchema()
        guard = BudgetGuard(store, dailyCapUsd=0.50, monthlySoftCapUsd=10.00, monthlyHardCapUsd=15.00)

        store.recordTokenUsage(
            provider="opengateway",
            model="deepseek/deepseek-v4.1-flash-eco",
            tier=ModelTier.L1_OPENGATEWAY,
            inputTokens=1000,
            cachedTokens=0,
            outputTokens=1000,
            costUsd=0.47,
            recordedAt=now,
        )

        # First reservation ($0.02) fits in $0.50 daily cap ($0.47 + $0.02 = $0.49 <= $0.50)
        d1, r1 = guard.reserveAndCheck(
            ModelTier.L1_OPENGATEWAY,
            "deepseek/deepseek-v4.1-flash-eco",
            provider="opengateway",
            maxEstimatedCostUsd=0.02,
            now=now,
        )
        assert d1.allowed is True and r1 is not None

        # Second concurrent reservation ($0.02) sees $0.49 reserved -> $0.51 > $0.50 -> blocked!
        d2, r2 = guard.reserveAndCheck(
            ModelTier.L1_OPENGATEWAY,
            "deepseek/deepseek-v4.1-flash-eco",
            provider="opengateway",
            maxEstimatedCostUsd=0.02,
            now=now,
        )
        assert d2.allowed is False and r2 is None

        # Releasing first reservation restores headroom
        guard.releaseReservation(r1)
        d3, r3 = guard.reserveAndCheck(
            ModelTier.L1_OPENGATEWAY,
            "deepseek/deepseek-v4.1-flash-eco",
            provider="opengateway",
            maxEstimatedCostUsd=0.02,
            now=now,
        )
        assert d3.allowed is True and r3 is not None
        guard.settleReservation(
            r3,
            model="deepseek/deepseek-v4.1-flash-eco",
            inputTokens=1000,
            cachedTokens=0,
            outputTokens=500,
        )
        # Double-settle on already-SETTLED reservation must fail
        with pytest.raises(ValueError, match="not active in RESERVED state"):
            guard.settleReservation(
                r3,
                model="deepseek/deepseek-v4.1-flash-eco",
                inputTokens=100,
                cachedTokens=0,
                outputTokens=100,
            )


def testDailyCapAndMonthlySoftThrottleAndHardCircuitBreaker(tmp_path: Path) -> None:
    day1 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
    day15 = datetime(2026, 11, 15, 9, 0, tzinfo=timezone.utc)
    with MemoryStore(tmp_path / "budget.db") as store:
        store.initSchema()
        guard = BudgetGuard(store, dailyCapUsd=0.50, monthlySoftCapUsd=10.00, monthlyHardCapUsd=15.00)

        store.recordTokenUsage(
            provider="opengateway",
            model="deepseek/deepseek-v4.1-flash-ultrafast",
            tier=ModelTier.L1_OPENGATEWAY,
            inputTokens=0,
            cachedTokens=0,
            outputTokens=0,
            costUsd=10.25,
            recordedAt=day1,
        )

        ecoDecision = guard.canCall(ModelTier.L1_OPENGATEWAY, "deepseek/deepseek-v4.1-flash-eco", now=day15)
        assert ecoDecision.allowed is True
        assert ecoDecision.throttled is True

        ultraDecision = guard.canCall(ModelTier.L1_OPENGATEWAY, "deepseek/deepseek-v4.1-flash-ultrafast", now=day15)
        assert ultraDecision.allowed is False

        l2ApiDecision = guard.canCall(ModelTier.L2_GEMINI_API, "gemini-4-neon", now=day15)
        assert l2ApiDecision.allowed is False

        store.recordTokenUsage(
            provider="opengateway",
            model="deepseek/deepseek-v4.1-flash-eco",
            tier=ModelTier.L1_OPENGATEWAY,
            inputTokens=0,
            cachedTokens=0,
            outputTokens=0,
            costUsd=4.80,
            recordedAt=day15,
        )

        hardBlocked = guard.canCall(ModelTier.L1_OPENGATEWAY, "deepseek/deepseek-v4.1-flash-eco", now=day15)
        assert hardBlocked.allowed is False
        assert "Monthly hard circuit breaker" in hardBlocked.reason

        assert guard.canCall(ModelTier.L0_DETERMINISTIC, "none", now=day15).allowed is True
        assert guard.canCall(ModelTier.L2_AGY_CLI, "agy-cli/gemini-4-hydrogen-medium", now=day15).allowed is True
