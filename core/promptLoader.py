"""Portable AGENTS.md loader and system prompt builders for mySecretary."""

from __future__ import annotations

import os
from pathlib import Path

from core.models import EnvProfile

DEFAULT_MAX_AGENTS_CHARS = 16_000


def resolveAgentsMdPaths(
    *,
    repoRoot: Path | None = None,
    explicitPath: Path | None = None,
    homeDir: Path | None = None,
) -> list[Path]:
    """Resolve AGENTS.md files in deterministic priority order, deduplicated by real path."""
    candidates: list[Path] = []

    if explicitPath is not None:
        candidates.append(explicitPath)

    envOverride = os.environ.get("MYSECRETARY_AGENTS_MD", "").strip()
    if envOverride:
        candidates.append(Path(envOverride))

    home = homeDir if homeDir is not None else Path.home()
    candidates.append(home / "AGENTS.md")

    root = repoRoot if repoRoot is not None else Path.cwd()
    candidates.append(root / "AGENTS.md")

    resolvedPaths: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        try:
            expanded = cand.expanduser()
            if not expanded.is_file():
                continue
            real = expanded.resolve()
        except OSError:
            continue
        if real in seen:
            continue
        seen.add(real)
        resolvedPaths.append(real)
    return resolvedPaths


def loadAgentsMd(
    *,
    repoRoot: Path | None = None,
    explicitPath: Path | None = None,
    homeDir: Path | None = None,
    maxChars: int = DEFAULT_MAX_AGENTS_CHARS,
) -> str:
    """Load and concatenate resolved AGENTS.md guidelines within maxChars."""
    if maxChars <= 0:
        raise ValueError("maxChars must be positive")

    paths = resolveAgentsMdPaths(
        repoRoot=repoRoot,
        explicitPath=explicitPath,
        homeDir=homeDir,
    )
    chunks: list[str] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            chunks.append(text)

    if not chunks:
        return ""

    combined = "\n\n---\n\n".join(chunks)
    if len(combined) > maxChars:
        marker = "\n[TRUNCATED]"
        cutoff = max(0, maxChars - len(marker))
        return combined[:cutoff].rstrip() + marker
    return combined


def buildSecretarySystemPrompt(
    profile: EnvProfile,
    *,
    agentsText: str | None = None,
    repoRoot: Path | None = None,
    explicitPath: Path | None = None,
    homeDir: Path | None = None,
    maxChars: int = DEFAULT_MAX_AGENTS_CHARS,
) -> str:
    """Build the L1 secretary system prompt combining active EnvProfile and AGENTS.md."""
    header = (
        "You are Beak's concise cross-device personal secretary. "
        f"Active profile: {profile.name} "
        f"(timezone={profile.timezone}, domains={','.join(profile.domainTags)}, "
        f"policy_ceiling={profile.policyTierCeiling.name})."
    )
    body = (
        loadAgentsMd(
            repoRoot=repoRoot,
            explicitPath=explicitPath,
            homeDir=homeDir,
            maxChars=maxChars,
        )
        if agentsText is None
        else agentsText.strip()
    )
    if not body:
        return header
    return f"{header}\n\nFollow these operating guidelines (AGENTS.md):\n\n{body}"


def buildBriefingSystemPrompt(
    profile: EnvProfile,
    *,
    agentsText: str | None = None,
    repoRoot: Path | None = None,
    explicitPath: Path | None = None,
    homeDir: Path | None = None,
    maxChars: int = DEFAULT_MAX_AGENTS_CHARS,
) -> str:
    """Build the proactive briefing system prompt combining briefing rules and AGENTS.md."""
    header = (
        "Format a crisp proactive secretary briefing. Keep exact times. "
        f"Active profile: {profile.name} (timezone={profile.timezone})."
    )
    body = (
        loadAgentsMd(
            repoRoot=repoRoot,
            explicitPath=explicitPath,
            homeDir=homeDir,
            maxChars=maxChars,
        )
        if agentsText is None
        else agentsText.strip()
    )
    if not body:
        return header
    return f"{header}\n\nFollow these operating guidelines (AGENTS.md):\n\n{body}"
