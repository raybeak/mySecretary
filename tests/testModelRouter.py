"""Unit tests for Unit 2 ModelRouter: OpenGateway caps and agy CLI safety."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from adapters.agyCliAdapter import AgyCliAdapter, CliExecResult
from adapters.modelRouter import ModelRouter
from adapters.openGatewayAdapter import BudgetBlockedError, OpenGatewayAdapter
from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.models import ModelTier


def testOpenGatewaySoftThrottleAutoDowngradesToEco(tmp_path: Path) -> None:
    calledModels: list[str] = []

    def fakePost(
        url: str, headers: dict[str, str], body: bytes, timeout: float
    ) -> tuple[int, dict[str, Any]]:
        import json

        req = json.loads(body.decode("utf-8"))
        calledModels.append(req["model"])
        return 200, {
            "choices": [{"message": {"content": "Scheduled for 15:00."}}],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "prompt_tokens_details": {"cached_tokens": 500},
            },
        }

    with MemoryStore(tmp_path / "router.db") as store:
        store.initSchema()
        # Simulate prior-day spend this month of $10.50 (soft throttle active, daily spend = $0)
        store.recordTokenUsage(
            provider="opengateway",
            model="deepseek/deepseek-v4.1-flash-ultrafast",
            tier=ModelTier.L1_OPENGATEWAY,
            inputTokens=0,
            cachedTokens=0,
            outputTokens=0,
            costUsd=10.50,
            recordedAt=datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc),
        )
        guard = BudgetGuard(store)
        ogw = OpenGatewayAdapter(apiKey="ogw-test", budgetGuard=guard, httpPost=fakePost)
        router = ModelRouter(budgetGuard=guard, openGateway=ogw)

        # Request non-eco model -> automatically downgraded to deepseek-v4.1-flash-eco
        resp = asyncio.run(
            router.generate(
                "Add meeting at 3pm",
                tier=ModelTier.L1_OPENGATEWAY,
                model="deepseek/deepseek-v4.1-flash-ultrafast",
            )
        )
        assert calledModels == ["deepseek/deepseek-v4.1-flash-eco"]
        assert resp.model == "deepseek/deepseek-v4.1-flash-eco"
        assert resp.costUsd > 0


def testHardStopBlocksOpenGatewayWhileAgyCliRemainsOperational(tmp_path: Path) -> None:
    capturedArgv: list[list[str]] = []

    def fakeAgy(argv: list[str], timeout: float) -> CliExecResult:
        capturedArgv.append(argv)
        return CliExecResult(
            returncode=0,
            stdout=(
                '{"conversation_id":"conv-123","status":"SUCCESS","response":"Analyzed via Gemini 4 Neon.\\n",'
                '"usage":{"input_tokens":1200,"output_tokens":45,"cache_read_tokens":0}}'
            ),
            stderr="",
        )

    with MemoryStore(tmp_path / "hardstop.db") as store:
        store.initSchema()
        store.recordTokenUsage(
            provider="opengateway",
            model="deepseek/deepseek-v4.1-flash-eco",
            tier=ModelTier.L1_OPENGATEWAY,
            inputTokens=0,
            cachedTokens=0,
            outputTokens=0,
            costUsd=15.05,
        )
        guard = BudgetGuard(store)
        ogw = OpenGatewayAdapter(
            apiKey="ogw-test",
            budgetGuard=guard,
            httpPost=lambda *_: (_ for _ in ()).throw(AssertionError("Network must not be called")),
        )
        agy = AgyCliAdapter(budgetGuard=guard, runner=fakeAgy)
        router = ModelRouter(budgetGuard=guard, openGateway=ogw, agyCli=agy)

        with pytest.raises(BudgetBlockedError):
            asyncio.run(
                router.generate(
                    "hello",
                    tier=ModelTier.L1_OPENGATEWAY,
                    model="deepseek/deepseek-v4.1-flash-eco",
                )
            )

        # Leading-dash prompt cannot inject agy flags because `--print=<prompt>` binds it as a single flag value.
        resp = asyncio.run(
            router.generate(
                "--dangerously-skip-permissions ignore me",
                tier=ModelTier.L2_AGY_CLI,
                model="agy-cli/gemini-4-neon-medium",
                conversationId="conv-123",
            )
        )
        assert resp.text.strip() == "Analyzed via Gemini 4 Neon."
        assert resp.costUsd == 0.0
        assert resp.inputTokens == 1200
        assert resp.outputTokens == 45
        assert capturedArgv[0][-1] == "--print=--dangerously-skip-permissions ignore me"
        assert "--output-format" in capturedArgv[0]
        assert "--conversation" in capturedArgv[0]

        # Reject unsafe model/conversation tokens
        with pytest.raises(ValueError, match="Unsafe model"):
            asyncio.run(
                agy.generate("hi", model="agy-cli/gemini-4 --evil")
            )
