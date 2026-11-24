"""Deny-by-default policy engine for Tailscale MCP spokes (T0/T1/T2 + path confinement)."""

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
    "runGatedCommand": PolicyTier.T2_ASK,
}

SAFE_T2_EXECUTABLES: frozenset[str] = frozenset(
    {"git", "ls", "cat", "rg", "uv", "just", "systemctl", "df", "free", "uptime"}
)

_FORBIDDEN_SUBCOMMANDS_OR_FLAGS: frozenset[str] = frozenset(
    {
        "rm",
        "shred",
        "dd",
        "sudo",
        "su",
        "bash",
        "sh",
        "zsh",
        "dash",
        "python",
        "python3",
        "-c",
        "--exec",
        "eval",
        "push",
        "clean",
        "reset",
    }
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
        raise SpokePolicyError(f"Access denied to sensitive path: {pathStr}")
    resolved = Path(pathStr).expanduser().resolve()
    if isSensitivePath(str(resolved)):
        raise SpokePolicyError(f"Access denied to resolved sensitive path: {resolved}")
    for root in allowedRoots:
        rootResolved = root.expanduser().resolve()
        if resolved == rootResolved or resolved.is_relative_to(rootResolved):
            return resolved
    raise SpokePolicyError(f"Path escapes allowed workspace roots: {pathStr}")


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
            raise SpokePolicyError(
                f"Profile '{self.profile.name}' ceiling {self.profile.policyTierCeiling.name} "
                f"blocks {toolName} ({requiredTier.name})"
            )

        try:
            self._validateArguments(toolName, args)
        except SpokePolicyError:
            raise
        except Exception as exc:
            # Fail closed if any predicate raises unexpectedly.
            raise SpokePolicyError(f"Policy predicate failed closed for {toolName}: {exc}") from exc

        if requiredTier == PolicyTier.T2_ASK:
            if self.approvalHandler is None:
                raise SpokePolicyError("T2 tool requires an approvalHandler (fail closed)")
            try:
                approved = bool(self.approvalHandler(toolName, args))
            except Exception as exc:
                raise SpokePolicyError(f"Approval handler failed closed: {exc}") from exc
            if not approved:
                raise SpokePolicyError(f"User denied T2 tool '{toolName}'")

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

        if toolName == "runGatedCommand":
            argv = args.get("argv")
            if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
                raise SpokePolicyError("runGatedCommand requires non-empty list[str] argv")
            exe = os.path.basename(argv[0])
            if exe not in SAFE_T2_EXECUTABLES:
                raise SpokePolicyError(f"Executable '{exe}' is not in SAFE_T2_EXECUTABLES")

            for token in argv[1:]:
                low = token.lower()
                if low in _FORBIDDEN_SUBCOMMANDS_OR_FLAGS:
                    raise SpokePolicyError(f"Forbidden command argument '{token}'")
                if isSensitivePath(token):
                    raise SpokePolicyError(f"Sensitive path blocked in command argument: {token}")
                if token.startswith("/") or token.startswith("~") or ".." in Path(token).parts:
                    confineToRoots(token, self.allowedRoots)

            cwd = str(args.get("cwd", self.allowedRoots[0]))
            confineToRoots(cwd, self.allowedRoots)
