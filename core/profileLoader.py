"""TOML environment profile loader and policy tier evaluator."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from core.models import EnvProfile, PolicyTier, parsePolicyTier

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

_REQUIRED_KEYS = (
    "name",
    "timezone",
    "domain_tags",
    "policy_tier_ceiling",
    "network_mode",
    "quiet_hours",
    "briefing_cron",
    "l1_provider",
    "l1_model",
    "l1_fast_model",
    "l2_provider",
    "l2_model",
    "schedule_sources",
)


def _validateHhMm(value: str, fieldName: str) -> str:
    if not isinstance(value, str) or not _HHMM_RE.match(value):
        raise ValueError(f"Field '{fieldName}' must use HH:MM 24h format, got: {value!r}")
    return value


def _validateNonEmptyStrList(raw: object, fieldName: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError(f"Field '{fieldName}' must be a non-empty list of strings")
    return tuple(x.strip() for x in raw)


def loadProfile(path: Path) -> EnvProfile:
    """Load and validate an EnvProfile from a TOML file."""
    if not path.is_file():
        raise FileNotFoundError(f"Profile file not found: {path}")

    with path.open("rb") as fh:
        data = tomllib.load(fh)

    missing = [key for key in _REQUIRED_KEYS if key not in data]
    if missing:
        raise ValueError(f"Profile '{path.name}' missing required keys: {', '.join(missing)}")

    quietHours = data["quiet_hours"]
    if not isinstance(quietHours, list) or len(quietHours) != 2:
        raise ValueError(f"Profile '{path.name}' quiet_hours must contain exactly [start, end]")

    startQuiet = _validateHhMm(quietHours[0], "quiet_hours[0]")
    endQuiet = _validateHhMm(quietHours[1], "quiet_hours[1]")
    briefingCron = _validateHhMm(data["briefing_cron"], "briefing_cron")

    for strKey in ("name", "timezone", "network_mode", "l1_provider", "l1_model", "l1_fast_model", "l2_provider", "l2_model"):
        val = data[strKey]
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Profile '{path.name}' field '{strKey}' must be a non-empty string")

    return EnvProfile(
        name=data["name"].strip(),
        timezone=data["timezone"].strip(),
        domainTags=_validateNonEmptyStrList(data["domain_tags"], "domain_tags"),
        policyTierCeiling=parsePolicyTier(str(data["policy_tier_ceiling"])),
        networkMode=data["network_mode"].strip(),
        quietHours=(startQuiet, endQuiet),
        briefingCron=briefingCron,
        l1Provider=data["l1_provider"].strip(),
        l1Model=data["l1_model"].strip(),
        l1FastModel=data["l1_fast_model"].strip(),
        l2Provider=data["l2_provider"].strip(),
        l2Model=data["l2_model"].strip(),
        scheduleSources=_validateNonEmptyStrList(data["schedule_sources"], "schedule_sources"),
    )


def loadProfileByName(profilesDir: Path, name: str) -> EnvProfile:
    """Resolve a profile by filename stem or declared profile name."""
    directPath = profilesDir / f"{name}.toml"
    if directPath.is_file():
        return loadProfile(directPath)

    for candidate in sorted(profilesDir.glob("*.toml")):
        profile = loadProfile(candidate)
        if profile.name == name:
            return profile

    raise FileNotFoundError(f"Profile '{name}' not found in {profilesDir}")


def validateAllProfiles(profilesDir: Path) -> list[EnvProfile]:
    """Validate every TOML profile inside profilesDir."""
    paths = sorted(profilesDir.glob("*.toml"))
    if not paths:
        raise FileNotFoundError(f"No .toml profiles found in {profilesDir}")
    return [loadProfile(p) for p in paths]


def isToolAllowed(profile: EnvProfile, requiredTier: PolicyTier) -> bool:
    """Return True if the active EnvProfile permits tools of requiredTier."""
    return int(requiredTier) <= int(profile.policyTierCeiling)
