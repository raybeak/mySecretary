"""Unit tests for BudgetGuard caps ($0.50/day, $10 soft, $15 hard) and agy-cli track."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.models import ModelTier


def testOpenGatewayPricingAndUnknownModelFailClosed(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "budget.db") as store:
        store.initSchema()
        guard = BudgetGuard(store)

        # deepseek-v4.1-flash-eco: $0.03/1M in, $0.0006/1M cache, $0.12/1M out
        cost = guard.estimateCostUsd(
            "deepseek/deepseek-v4.1-flash-eco",
            inputTokens=2_000_000,
            cachedTokens=1_000_000,
            outputTokens=1_000_000,
        )
        assert cost == pytest.approx(0.03 + 0.0006 + 0.12, rel=1e-9)

        with pytest.raises(ValueError, match="Unregistered paid model"):
            guard.canCall(ModelTier.L1_OPENGATEWAY, "unknown/expensive-model")


def testDailyCapBlocksPaidCalls(tmp_path: Path) -> None:
    now = datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc)
    with MemoryStore(tmp_path / "budget.db") as store:
        store.initSchema()
        guard = BudgetGuard(store, dailyCapUsd=0.50, monthlySoftCapUsd=10.00, monthlyHardCapUsd=15.00)

        store.recordTokenUsage(
            provider="opengateway",
            model="deepseek/deepseek-v4.1-flash-eco",
            tier=ModelTier.L1_OPENGATEWAY,
            inputTokens=1000,
            cachedTokens=0,
            outputTokens=1000,
            costUsd=0.50,
            recordedAt=now,
        )

        blocked = guard.canCall(ModelTier.L1_OPENGATEWAY, "deepseek/deepseek-v4.1-flash-eco", now=now)
        assert blocked.allowed is False
        assert "Daily spend cap" in blocked.reason

        # L0 and agy-cli remain available even when daily paid cap is hit.
        assert guard.canCall(ModelTier.L0_DETERMINISTIC, "none", now=now).allowed is True
        assert guard.canCall(ModelTier.L2_AGY_CLI, "agy-cli/gemini-4-neon-medium", now=now).allowed is True


def testMonthlySoftThrottleAndHardCircuitBreaker(tmp_path: Path) -> None:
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

        # At $10.25: eco models allowed (throttled), non-eco & L2_API blocked.
        ecoDecision = guard.canCall(ModelTier.L1_OPENGATEWAY, "deepseek/deepseek-v4.1-flash-eco", now=day15)
        assert ecoDecision.allowed is True
        assert ecoDecision.throttled is True

        ultraDecision = guard.canCall(ModelTier.L1_OPENGATEWAY, "deepseek/deepseek-v4.1-flash-ultrafast", now=day15)
        assert ultraDecision.allowed is False

        l2ApiDecision = guard.canCall(ModelTier.L2_GEMINI_API, "gemini-4-neon", now=day15)
        assert l2ApiDecision.allowed is False

        # Push spend over $15.00 hard circuit breaker.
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

        # L0 and agy CLI subscription track still stay active.
        assert guard.canCall(ModelTier.L0_DETERMINISTIC, "none", now=day15).allowed is True
        assert guard.canCall(ModelTier.L2_AGY_CLI, "agy-cli/gemini-4-hydrogen-medium", now=day15).allowed is True
