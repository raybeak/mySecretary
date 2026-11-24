"""Durable offline device queue service with profile ceiling enforcement."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from adapters.telegramAdapter import redactSecrets
from core.memoryStore import MemoryStore
from core.models import DeviceQueueItem, EnvProfile, PolicyTier
from core.profileLoader import isToolAllowed
from ports.chatPort import ChatPort, OutgoingMessage
from ports.deviceSpokePort import DeviceSpokePort, SpokeCommandResult


class DeviceQueueService:
    """Enqueues offline device jobs and drains them upon spoke heartbeat."""

    def __init__(
        self,
        *,
        store: MemoryStore,
        spokePort: DeviceSpokePort,
        profile: EnvProfile,
        chatPort: ChatPort | None = None,
    ) -> None:
        self.store = store
        self.spokePort = spokePort
        self.profile = profile
        self.chatPort = chatPort

    def enqueue(
        self,
        *,
        targetDevice: str,
        toolName: str,
        tier: PolicyTier,
        payload: dict[str, Any],
        ttlSeconds: int = 86_400,
        now: datetime | None = None,
    ) -> DeviceQueueItem:
        """Validate profile tier ceiling before persisting an offline job."""
        if not isToolAllowed(self.profile, tier):
            raise PermissionError(
                f"Profile '{self.profile.name}' ({self.profile.policyTierCeiling.name}) "
                f"forbids queueing {toolName} ({tier.name})"
            )
        return self.store.enqueueDeviceJob(
            targetDevice=targetDevice,
            toolName=toolName,
            tier=tier,
            payload=payload,
            ttlSeconds=ttlSeconds,
            now=now,
        )

    async def onDeviceHeartbeat(
        self,
        targetDevice: str,
        *,
        chatId: str,
        now: datetime | None = None,
    ) -> list[SpokeCommandResult]:
        """Drain active non-expired jobs for targetDevice and notify ChatPort."""
        pending = self.store.drainPendingJobs(targetDevice, now=now)
        if not pending:
            return []

        results: list[SpokeCommandResult] = []
        summaryLines: list[str] = [f"Offline queue drained for {targetDevice} ({len(pending)} job(s)):"]

        for job in pending:
            if not isToolAllowed(self.profile, job.tier):
                res = SpokeCommandResult(
                    device=targetDevice,
                    toolName=job.toolName,
                    status="DENIED",
                    output={"error": f"Blocked by profile {self.profile.name}"},
                )
                self.store.markJobDone(job.id, status="DENIED", result=res.output)
            else:
                payload = json.loads(job.payloadJson)
                res = await self.spokePort.invokeTool(
                    targetDevice, job.toolName, job.tier, payload
                )
                finalStatus = (
                    res.status
                    if res.status in {"COMPLETED", "DENIED", "FAILED"}
                    else "FAILED"
                )
                self.store.markJobDone(job.id, status=finalStatus, result=res.output)
            results.append(res)
            summaryLines.append(f"- #{job.id} {job.toolName}: {res.status}")

        if self.chatPort is not None:
            await self.chatPort.sendMessage(
                OutgoingMessage(chatId=chatId, text=redactSecrets("\n".join(summaryLines)))
            )

        return results
