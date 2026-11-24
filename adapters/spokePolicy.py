"""Deny-by-default policy engine with schema-locked fixed T2 actions (no arbitrary argv)."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from typing import Any, Callable

from core.models import EnvProfile, PolicyTier
from core.profileLoader import isToolAllowed

_TAILSCALE_V4_NET = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6_NET = ipaddress.ip_network("fd7a:115c:a1e0::/48")

TOOL_TIERS: dict[str, PolicyTier] = {
    "getSwayContext": PolicyTier.T0_READONLY,
    "getRepoStatus": PolicyTier.T0_READONLY,
    "searchWorkspace": PolicyTier.T0_READONLY,
    "getSystemHealth": PolicyTier.T0_READONLY,
    "sendDesktopNotification": PolicyTier.T1_NOTIFY,
    "clipboardSync": PolicyTier.T1_NOTIFY,
    "runFixedAction": PolicyTier.T2_ASK,
}

FIXED_T2_ACTIONS: frozenset[str] = frozenset(
    {"git_diff_stat", "git_log_recent", "systemctl_status_user", "just_check"}
)

ALLOWED_SYSTEMD_USER_UNITS: frozenset[str] = frozenset(
    {"mySecretaryHub.service", "mySecretarySpoke.service", "tailscaled.service"}
)

_SENSITIVE_NAMES: frozenset[str] = frozenset(
    {
        ".gnupg",
        ".ssh",
        ".env",
        "shadow",
        "sudoers",
        "id_ed25519",
        "id_rsa",
        "authorized_keys",
        "gpg-recipients",
    }
)

ApprovalHandlerFn = Callable[[str, dict[str, Any]], bool]


class SpokePolicyError(PermissionError):
    """Raised when a spoke tool request is denied by policy."""


def validateBindAddress(host: str, *, allowLoopbackForTest: bool = False) -> str:
    """Allow binding ONLY to Tailscale CGNAT/ULA IPs (or loopback in explicit test mode)."""
    ip = ipaddress.ip_address(host.strip())
    if ip.is_unspecified or ip.is_multicast:
        raise ValueError(f"Refusing wildcard/multicast bind address: {host}")
    if ip.is_loopback:
        if allowLoopbackForTest:
            return str(ip)
        raise ValueError(f"Loopback bind address {host} requires allowLoopbackForTest=True")
    if isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_V4_NET:
        return str(ip)
    if isinstance(ip, ipaddress.IPv6Address) and ip in _TAILSCALE_V6_NET:
        return str(ip)
    raise ValueError(f"Refusing non-Tailscale bind address: {host}")


def isSensitivePath(pathStr: str) -> bool:
    """Return True if pathStr (or its resolved symlink target) touches protected secrets."""
    raw = pathStr.strip()
    if not raw:
        return False
    candidates = [Path(raw)]
    try:
        candidates.append(Path(raw).expanduser().resolve())
    except OSError:
        return True

    for cand in candidates:
        partsLower = {part.lower() for part in cand.parts}
        if partsLower & _SENSITIVE_NAMES:
            return True
        nameLower = cand.name.lower()
        if (
            nameLower.endswith(".gpg")
            or nameLower == ".env"
            or nameLower.startswith(".env.")
            or (nameLower.endswith(".json") and "token" in nameLower)
        ):
            return True
        sLower = str(cand).lower()
        if sLower.startswith("/etc/shadow") or sLower.startswith("/etc/sudoers"):
            return True
    return False


def confineToRoots(pathStr: str, allowedRoots: tuple[Path, ...]) -> Path:
    """Resolve pathStr and verify it resides under allowedRoots and is non-sensitive."""
    if not allowedRoots:
        raise SpokePolicyError("No allowedRoots configured")
    if isSensitivePath(pathStr):
        raise SpokePolicyError("Access denied to sensitive path")
    resolved = Path(pathStr).expanduser().resolve()
    if isSensitivePath(str(resolved)):
        raise SpokePolicyError("Access denied to resolved sensitive path")
    for root in allowedRoots:
        rootResolved = root.expanduser().resolve()
        if resolved == rootResolved or resolved.is_relative_to(rootResolved):
            return resolved
    raise SpokePolicyError("Path escapes allowed workspace roots")


def buildFixedT2Argv(action: str, args: dict[str, Any], allowedRoots: tuple[Path, ...]) -> tuple[list[str], Path]:
    """Build a strictly schema-locked argv list for fixed T2 actions (no arbitrary argv)."""
    if action not in FIXED_T2_ACTIONS:
        raise SpokePolicyError(f"Unsupported T2 action: {action}")

    cwd = confineToRoots(str(args.get("cwd") or allowedRoots[0]), allowedRoots)

    if action == "git_diff_stat":
        return ["git", "-C", str(cwd), "--no-pager", "diff", "--stat"], cwd

    if action == "git_log_recent":
        limitRaw = args.get("limit", 5)
        if isinstance(limitRaw, bool) or not isinstance(limitRaw, int) or not (1 <= limitRaw <= 20):
            raise SpokePolicyError("git_log_recent limit must be int in [1, 20]")
        return ["git", "-C", str(cwd), "--no-pager", "log", "--oneline", "-n", str(limitRaw)], cwd

    if action == "systemctl_status_user":
        unit = str(args.get("unit", "")).strip()
        if unit not in ALLOWED_SYSTEMD_USER_UNITS:
            raise SpokePolicyError("Unit not in ALLOWED_SYSTEMD_USER_UNITS")
        return ["systemctl", "--user", "status", "--no-pager", unit], cwd

    if action == "just_check":
        # Strictly run `just check` only on an explicitly registered root directory.
        if cwd not in allowedRoots:
            raise SpokePolicyError("just_check allowed only at exact workspace root")
        return ["just", "check"], cwd

    raise SpokePolicyError("Unsupported T2 action")


class SpokePolicyEngine:
    """Deny-by-default authorization guard for remote spoke tools."""

    def __init__(
        self,
        *,
        profile: EnvProfile,
        allowedRoots: tuple[Path, ...],
        approvalHandler: ApprovalHandlerFn | None = None,
    ) -> None:
        self.profile = profile
        self.allowedRoots = tuple(r.expanduser().resolve() for r in allowedRoots)
        self.approvalHandler = approvalHandler

    def authorize(self, toolName: str, args: dict[str, Any]) -> PolicyTier:
        """Authorize toolName + args; fails closed on any policy mismatch or exception."""
        if toolName not in TOOL_TIERS:
            raise SpokePolicyError(f"Unknown or unregistered spoke tool: {toolName}")
        requiredTier = TOOL_TIERS[toolName]

        if not isToolAllowed(self.profile, requiredTier):
            raise SpokePolicyError("Tool exceeds active profile policy_tier_ceiling")

        try:
            self._validateArguments(toolName, args)
        except SpokePolicyError:
            raise
        except Exception as exc:
            raise SpokePolicyError("Policy predicate failed closed") from exc

        if requiredTier == PolicyTier.T2_ASK:
            if self.approvalHandler is None:
                raise SpokePolicyError("T2 tool requires an approvalHandler (fail closed)")
            try:
                approved = bool(self.approvalHandler(toolName, args))
            except Exception as exc:
                raise SpokePolicyError("Approval handler failed closed") from exc
            if not approved:
                raise SpokePolicyError("User denied T2 tool")

        return requiredTier

    def _validateArguments(self, toolName: str, args: dict[str, Any]) -> None:
        if toolName == "searchWorkspace":
            rootArg = str(args.get("root", "")).strip()
            if rootArg:
                confineToRoots(rootArg, self.allowedRoots)
            return

        if toolName == "getRepoStatus":
            repoArg = str(args.get("repoPath", "")).strip()
            if repoArg:
                confineToRoots(repoArg, self.allowedRoots)
            return

        if toolName == "runFixedAction":
            action = str(args.get("action", "")).strip()
            buildFixedT2Argv(action, args, self.allowedRoots)
