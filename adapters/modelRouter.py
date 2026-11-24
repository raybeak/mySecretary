"""Unified ModelPort router separating L0, OpenGateway L1, and agy CLI L2."""

from __future__ import annotations

from adapters.agyCliAdapter import AgyCliAdapter
from adapters.openGatewayAdapter import BudgetBlockedError, OpenGatewayAdapter
from core.budgetGuard import ECO_OPENGATEWAY_MODELS, BudgetGuard
from core.models import ModelTier
from ports.modelPort import ModelPort, ModelResponse


class ModelRouter(ModelPort):
    """Routes prompts across L0 ($0), OpenGateway L1, and agy CLI L2 ($0 API cost)."""

    def __init__(
        self,
        *,
        budgetGuard: BudgetGuard,
        openGateway: OpenGatewayAdapter | None = None,
        agyCli: AgyCliAdapter | None = None,
        ecoFallbackModel: str = "deepseek/deepseek-v4.1-flash-eco",
        allowAgyFallbackOnHardStop: bool = False,
        agyFallbackModel: str = "agy-cli/gemini-4-hydrogen-medium",
    ) -> None:
        self.budgetGuard = budgetGuard
        self.openGateway = openGateway
        self.agyCli = agyCli
        self.ecoFallbackModel = ecoFallbackModel
        self.allowAgyFallbackOnHardStop = allowAgyFallbackOnHardStop
        self.agyFallbackModel = agyFallbackModel

    async def generate(
        self,
        prompt: str,
        *,
        tier: ModelTier,
        model: str,
        systemPrompt: str = "",
        conversationId: str | None = None,
    ) -> ModelResponse:
        """Route model invocation enforcing soft throttle eco downgrade and hard cap."""
        if tier == ModelTier.L0_DETERMINISTIC:
            return ModelResponse(
                provider="deterministic",
                model="l0",
                tier=ModelTier.L0_DETERMINISTIC,
                text="",
                costUsd=0.0,
            )

        if tier == ModelTier.L2_AGY_CLI:
            if self.agyCli is None:
                raise RuntimeError("AgyCliAdapter is not configured")
            return await self.agyCli.generate(
                prompt,
                model=model,
                systemPrompt=systemPrompt,
                conversationId=conversationId,
            )

        if tier == ModelTier.L1_OPENGATEWAY:
            if self.openGateway is None:
                raise RuntimeError("OpenGatewayAdapter is not configured")
            decision = self.budgetGuard.canCall(ModelTier.L1_OPENGATEWAY, model)
            targetModel = model
            if not decision.allowed and decision.throttled and model not in ECO_OPENGATEWAY_MODELS:
                ecoDecision = self.budgetGuard.canCall(
                    ModelTier.L1_OPENGATEWAY, self.ecoFallbackModel
                )
                if ecoDecision.allowed:
                    targetModel = self.ecoFallbackModel
                    decision = ecoDecision

            if not decision.allowed:
                if self.allowAgyFallbackOnHardStop and self.agyCli is not None:
                    return await self.agyCli.generate(
                        prompt,
                        model=self.agyFallbackModel,
                        systemPrompt=systemPrompt,
                        conversationId=conversationId,
                    )
                raise BudgetBlockedError(decision.reason)

            return await self.openGateway.generate(
                prompt,
                model=targetModel,
                systemPrompt=systemPrompt,
            )

        raise BudgetBlockedError(f"Direct paid tier {tier.value} disabled; use L1 OpenGateway or L2 agy-cli")
