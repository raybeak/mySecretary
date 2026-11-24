"""Unit tests for TOML EnvProfile loading and policy tier gating."""

from pathlib import Path

import pytest

from core.models import PolicyTier
from core.profileLoader import isToolAllowed, loadProfile, loadProfileByName, validateAllProfiles

PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"


def testAllSampleProfilesValidate() -> None:
    profiles = validateAllProfiles(PROFILES_DIR)
    names = {p.name for p in profiles}
    assert {"personal", "school", "workplace"} <= names


def testPolicyCeilingEnforcement() -> None:
    personal = loadProfileByName(PROFILES_DIR, "personal")
    school = loadProfileByName(PROFILES_DIR, "schoolExample")
    workplace = loadProfileByName(PROFILES_DIR, "workplaceExample")

    assert isToolAllowed(personal, PolicyTier.T0_READONLY) is True
    assert isToolAllowed(personal, PolicyTier.T2_ASK) is True

    assert isToolAllowed(school, PolicyTier.T0_READONLY) is True
    assert isToolAllowed(school, PolicyTier.T1_NOTIFY) is False
    assert isToolAllowed(school, PolicyTier.T2_ASK) is False

    assert isToolAllowed(workplace, PolicyTier.T0_READONLY) is True
    assert isToolAllowed(workplace, PolicyTier.T2_ASK) is False


def testInvalidPolicyTierRejected(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text(
        (PROFILES_DIR / "personal.toml").read_text().replace("T2_ASK", "T99_ROOT"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid policy_tier_ceiling"):
        loadProfile(bad)
