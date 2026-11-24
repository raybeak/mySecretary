"""Domain models and enumerations for mySecretary."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum


class PolicyTier(IntEnum):
    """Tool execution permission ceiling ordered by ascending risk."""

    T0_READONLY = 0
    T1_NOTIFY = 1
    T2_ASK = 2


def parsePolicyTier(raw: str) -> PolicyTier:
    """Parse a PolicyTier from its canonical string name."""
    normalized = raw.strip().upper()
    try:
        return PolicyTier[normalized]
    except KeyError as exc:
        valid = ", ".join(member.name for member in PolicyTier)
        raise ValueError(f"Invalid policy_tier_ceiling '{raw}'. Expected one of: {valid}") from exc


class ModelTier(StrEnum):
    """Execution routing tiers separating zero-cost, low-cap API, and AGY CLI."""

    L0_DETERMINISTIC = "L0"
    L1_OPENGATEWAY = "L1"
    L2_AGY_CLI = "L2"
    L2_GEMINI_API = "L2_API"


@dataclass(frozen=True)
class EnvProfile:
    """Declarative environment profile for adapting across home, school, and work."""

    name: str
    timezone: str
    domainTags: tuple[str, ...]
    policyTierCeiling: PolicyTier
    networkMode: str
    quietHours: tuple[str, str]
    briefingCron: str
    l1Provider: str
    l1Model: str
    l1FastModel: str
    l2Provider: str
    l2Model: str
    scheduleSources: tuple[str, ...]


@dataclass(frozen=True)
class ModelPricing:
    """Per-million-token pricing in USD."""

    inputPer1M: float
    cachedPer1M: float
    outputPer1M: float


@dataclass(frozen=True)
class BudgetDecision:
    """Authorization decision returned by BudgetGuard before model invocation."""

    allowed: bool
    reason: str
    throttled: bool
    dailySpendUsd: float
    monthlySpendUsd: float


@dataclass(frozen=True)
class TokenUsageRecord:
    """Persisted token and cost ledger entry."""

    id: int
    recordedAt: str
    provider: str
    model: str
    tier: ModelTier
    inputTokens: int
    cachedTokens: int
    outputTokens: int
    costUsd: float
    note: str = ""


@dataclass(frozen=True)
class Episode:
    """Conversational or system event recorded for cross-device memory."""

    id: int
    createdAt: str
    device: str
    domainTag: str
    role: str
    content: str
    metadataJson: str = "{}"


@dataclass(frozen=True)
class SemanticFact:
    """Long-term structured user fact scoped by domain tag."""

    id: int
    updatedAt: str
    domainTag: str
    factKey: str
    factValue: str
    confidence: float
    sourceDevice: str


@dataclass(frozen=True)
class DeviceQueueItem:
    """Durable command queued for an offline device spoke."""

    id: int
    createdAt: str
    expiresAt: str
    targetDevice: str
    toolName: str
    tier: PolicyTier
    payloadJson: str
    status: str
    resultJson: str | None = None
