"""Non-interactive `agy` CLI L2 adapter leveraging fixed-plan Gemini 4 subscription."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass
from typing import Callable

from core.budgetGuard import MAX_TOKENS_PER_CALL, BudgetGuard
from core.models import ModelTier
from ports.modelPort import ModelResponse

logger = logging.getLogger(__name__)
_SAFE_TOKEN_RE = re.compile(r"^[a-zA-Z0-9._-]+$")


@dataclass(frozen=True)
class CliExecResult:
    """Minimal subprocess output contract for testability."""

    returncode: int
    stdout: str
    stderr: str


CliRunnerFn = Callable[[list[str], float], CliExecResult]


class AgyCliError(RuntimeError):
    """Sanitized runtime error from `agy` CLI execution."""


def _defaultRunner(argv: list[str], timeoutSec: float) -> CliExecResult:
    proc = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeoutSec,
        shell=False,
    )
    return CliExecResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def _sanitizeTokenInt(raw: object) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    if raw < 0:
        return 0
    return min(raw, MAX_TOKENS_PER_CALL)


def _extractTextFromJson(rawStdout: str) -> tuple[str, int, int]:
    """Extract assistant response text and bounded token counts from `agy --output-format json`."""
    stripped = rawStdout.strip()
    if not stripped:
        return "", 0, 0
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return stripped, 0, 0

    if isinstance(parsed, dict):
        text = (
            parsed.get("response")
            or parsed.get("text")
            or parsed.get("content")
            or parsed.get("message")
            or ""
        )
        if not text and isinstance(parsed.get("result"), str):
            text = parsed["result"]
        usage = parsed.get("usage") or {}
        inTok = _sanitizeTokenInt(usage.get("input_tokens", usage.get("prompt_tokens", 0)))
        outTok = _sanitizeTokenInt(usage.get("output_tokens", usage.get("completion_tokens", 0)))
        return str(text or stripped), inTok, outTok
    return stripped, 0, 0


class AgyCliAdapter:
    """Executes `agy -p --output-format json` safely without shell interpolation."""

    def __init__(
        self,
        *,
        budgetGuard: BudgetGuard,
        agyBin: str = "agy",
        runner: CliRunnerFn | None = None,
        timeoutSec: float = 120.0,
    ) -> None:
        self.budgetGuard = budgetGuard
        self.agyBin = agyBin
        self._runner = runner or _defaultRunner
        self._timeoutSec = timeoutSec

    @staticmethod
    def _validateAgyModel(model: str) -> str:
        if not model.startswith("agy-cli/"):
            raise ValueError(f"AgyCliAdapter requires 'agy-cli/<model>' identifier, got {model!r}")
        rawModel = model.split("/", 1)[1]
        if not _SAFE_TOKEN_RE.match(rawModel):
            raise ValueError(f"Unsafe model identifier rejected: {rawModel!r}")
        return rawModel

    async def generate(
        self,
        prompt: str,
        *,
        model: str,
        systemPrompt: str = "",
        conversationId: str | None = None,
    ) -> ModelResponse:
        """Run `agy --output-format json --print=<prompt>` safely with stdin=/dev/null."""
        rawModel = self._validateAgyModel(model)
        decision = self.budgetGuard.canCall(ModelTier.L2_AGY_CLI, model)
        if not decision.allowed:
            raise AgyCliError(decision.reason)

        argv = [
            self.agyBin,
            "--output-format",
            "json",
            "--model",
            rawModel,
        ]
        if conversationId is not None:
            if not _SAFE_TOKEN_RE.match(conversationId):
                raise ValueError(f"Unsafe conversationId rejected: {conversationId!r}")
            argv.extend(["--conversation", conversationId])

        fullPrompt = f"{systemPrompt.strip()}\n\n{prompt}" if systemPrompt.strip() else prompt
        argv.append(f"--print={fullPrompt}")

        res = self._runner(argv, self._timeoutSec)
        if res.returncode != 0:
            logger.warning("agy CLI failed with exit code %s", res.returncode)
            raise AgyCliError(f"agy CLI execution failed (exit={res.returncode})")

        text, inTok, outTok = _extractTextFromJson(res.stdout)
        self.budgetGuard.recordUsage(
            provider="agy-cli",
            model=model,
            tier=ModelTier.L2_AGY_CLI,
            inputTokens=inTok,
            cachedTokens=0,
            outputTokens=outTok,
            note="subscription-track",
        )
        return ModelResponse(
            provider="agy-cli",
            model=model,
            tier=ModelTier.L2_AGY_CLI,
            text=text,
            inputTokens=inTok,
            cachedTokens=0,
            outputTokens=outTok,
            costUsd=0.0,
        )
