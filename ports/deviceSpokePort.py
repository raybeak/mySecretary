"""DeviceSpokePort protocol for cross-device Tailscale MCP spokes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from core.models import PolicyTier


@dataclass(frozen=True)
class SpokeCommandResult:
    """Execution result from a remote device spoke or queued job."""

    device: str
    toolName: str
    status: str
    output: dict[str, Any]


class DeviceSpokePort(Protocol):
    """Port interface for invoking gated tools on Laptop, Desktop, and VMs."""

    async def invokeTool(
        self,
        targetDevice: str,
        toolName: str,
        tier: PolicyTier,
        payload: dict[str, Any],
    ) -> SpokeCommandResult:
        """Invoke a tool on a target spoke or enqueue if offline."""
        ...
