"""DeviceSpokePort client with automatic offline SQLite deviceQueue fallback."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable

from core.memoryStore import MemoryStore
from core.models import PolicyTier
from ports.deviceSpokePort import DeviceSpokePort, SpokeCommandResult

SpokeHttpPostFn = Callable[[str, dict[str, str], bytes, float], tuple[int, dict[str, Any]]]


def _defaultSpokePost(
    url: str, headers: dict[str, str], body: bytes, timeoutSec: float
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeoutSec) as resp:
        return int(resp.status), json.loads(resp.read().decode("utf-8"))


class DeviceSpokeClient(DeviceSpokePort):
    """Calls registered Tailscale MCP spokes or enqueues jobs when offline."""

    def __init__(
        self,
        *,
        endpoints: dict[str, str],
        authToken: str,
        memoryStore: MemoryStore,
        httpPost: SpokeHttpPostFn | None = None,
        timeoutSec: float = 8.0,
        defaultTtlSeconds: int = 86_400,
    ) -> None:
        self.endpoints = dict(endpoints)
        self._authToken = authToken
        self.memoryStore = memoryStore
        self._httpPost = httpPost or _defaultSpokePost
        self._timeoutSec = timeoutSec
        self._defaultTtlSeconds = defaultTtlSeconds

    async def invokeTool(
        self,
        targetDevice: str,
        toolName: str,
        tier: PolicyTier,
        payload: dict[str, Any],
    ) -> SpokeCommandResult:
        """Invoke tool on targetDevice over Tailscale HTTP or queue if unreachable."""
        endpoint = self.endpoints.get(targetDevice)
        if not endpoint:
            job = self.memoryStore.enqueueDeviceJob(
                targetDevice=targetDevice,
                toolName=toolName,
                tier=tier,
                payload=payload,
                ttlSeconds=self._defaultTtlSeconds,
            )
            return SpokeCommandResult(
                device=targetDevice,
                toolName=toolName,
                status="PENDING_DEVICE_ONLINE",
                output={"jobId": job.id, "reason": "device endpoint not registered"},
            )

        rpcBody = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": toolName, "arguments": payload},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._authToken}",
            "Content-Type": "application/json",
        }
        try:
            status, resp = self._httpPost(
                f"{endpoint.rstrip('/')}/mcp", headers, rpcBody, self._timeoutSec
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            job = self.memoryStore.enqueueDeviceJob(
                targetDevice=targetDevice,
                toolName=toolName,
                tier=tier,
                payload=payload,
                ttlSeconds=self._defaultTtlSeconds,
            )
            return SpokeCommandResult(
                device=targetDevice,
                toolName=toolName,
                status="PENDING_DEVICE_ONLINE",
                output={"jobId": job.id, "reason": str(exc)},
            )

        if status >= 400 or "error" in resp:
            errMsg = str((resp.get("error") or {}).get("message", f"HTTP {status}"))
            return SpokeCommandResult(
                device=targetDevice,
                toolName=toolName,
                status="DENIED" if "denied" in errMsg.lower() else "FAILED",
                output={"error": errMsg},
            )

        return SpokeCommandResult(
            device=targetDevice,
            toolName=toolName,
            status="COMPLETED",
            output=dict(resp.get("result") or {}),
        )
