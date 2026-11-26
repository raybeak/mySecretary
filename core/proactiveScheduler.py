"""Profile-aware proactive Dot scheduler respecting quiet_hours, deduplication, and BudgetGuard."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.icsFeedAdapter import CompositeScheduleService
from adapters.openGatewayAdapter import BudgetBlockedError
from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.models import EnvProfile, ModelTier
from core.promptLoader import buildBriefingSystemPrompt
from ports.chatPort import ChatPort, OutgoingMessage
from ports.modelPort import ModelPort
from ports.schedulePort import ScheduleEvent, TaskItem


@dataclass(frozen=True)
class BriefingResult:
    """Outcome of a proactive briefing or conflict check tick."""

    sent: bool
    reason: str
    usedLlm: bool
    text: str


def _parseHhMm(raw: str) -> time:
    hh, mm = raw.split(":", 1)
    return time(hour=int(hh), minute=int(mm))


def isQuietHours(profile: EnvProfile, nowUtc: datetime) -> bool:
    """Return True if nowUtc falls within profile.quietHours in profile.timezone."""
    ref = nowUtc if nowUtc.tzinfo else nowUtc.replace(tzinfo=timezone.utc)
    localNow = ref.astimezone(ZoneInfo(profile.timezone)).timetz().replace(tzinfo=None)
    startT = _parseHhMm(profile.quietHours[0])
    endT = _parseHhMm(profile.quietHours[1])

    if startT == endT:
        return False
    if startT < endT:
        return startT <= localNow < endT
    return localNow >= startT or localNow < endT


def findOverlappingPairs(
    events: list[ScheduleEvent],
) -> list[tuple[ScheduleEvent, ScheduleEvent]]:
    """Find pairs of events whose time windows overlap."""
    ordered = sorted(events, key=lambda e: (e.startAt, e.endAt))
    pairs: list[tuple[ScheduleEvent, ScheduleEvent]] = []
    for idx, first in enumerate(ordered):
        for second in ordered[idx + 1 :]:
            if second.startAt >= first.endAt:
                break
            if first.startAt < second.endAt and second.startAt < first.endAt:
                pairs.append((first, second))
    return pairs


def _formatDeterministicBriefing(
    *,
    localDateStr: str,
    tzName: str,
    events: list[ScheduleEvent],
    overlaps: list[tuple[ScheduleEvent, ScheduleEvent]],
    tasks: list[TaskItem],
) -> str:
    tz = ZoneInfo(tzName)
    lines: list[str] = [f"Morning Briefing ({localDateStr}, {tzName}):"]
    if events:
        lines.append("Schedule:")
        for ev in events:
            st = ev.startAt.astimezone(tz).strftime("%H:%M")
            en = ev.endAt.astimezone(tz).strftime("%H:%M")
            ro = " [RO]" if ev.readOnly else ""
            lines.append(f"- {st}-{en} {ev.title}{ro}")
    else:
        lines.append("Schedule: (no events)")

    if overlaps:
        lines.append("Conflicts:")
        for a, b in overlaps:
            lines.append(f"- OVERLAP: {a.title} <-> {b.title}")

    if tasks:
        lines.append("Open Tasks:")
        for t in tasks:
            lines.append(f"- [{t.externalId}] {t.title}")
    else:
        lines.append("Open Tasks: (none)")

    return "\n".join(lines)


class ProactiveScheduler:
    """Generates budget-aware morning briefings with once-per-day deduplication."""

    def __init__(
        self,
        *,
        profile: EnvProfile,
        scheduleService: CompositeScheduleService,
        memoryStore: MemoryStore,
        budgetGuard: BudgetGuard,
        modelRouter: ModelPort,
        chatPort: ChatPort,
        briefingSystemPrompt: str | None = None,
    ) -> None:
        self.profile = profile
        self.scheduleService = scheduleService
        self.memoryStore = memoryStore
        self.budgetGuard = budgetGuard
        self.modelRouter = modelRouter
        self.chatPort = chatPort
        self.briefingSystemPrompt = (
            briefingSystemPrompt
            if briefingSystemPrompt is not None
            else buildBriefingSystemPrompt(profile)
        )

    async def buildMorningBriefing(self, nowUtc: datetime) -> tuple[str, bool]:
        """Build morning briefing, automatically downgrading to L0 at soft throttle."""
        ref = nowUtc if nowUtc.tzinfo else nowUtc.replace(tzinfo=timezone.utc)
        tz = ZoneInfo(self.profile.timezone)
        localDate = ref.astimezone(tz).date()

        events, tasks = await self.scheduleService.getDailyAgenda(
            localDate, self.profile.timezone
        )
        overlaps = findOverlappingPairs(events)
        l0Text = _formatDeterministicBriefing(
            localDateStr=localDate.isoformat(),
            tzName=self.profile.timezone,
            events=events,
            overlaps=overlaps,
            tasks=tasks,
        )

        decision = self.budgetGuard.canCall(
            ModelTier.L1_OPENGATEWAY, self.profile.l1Model, now=ref
        )
        if not decision.allowed or decision.throttled:
            return l0Text, False

        try:
            resp = await self.modelRouter.generate(
                f"Summarize concisely in <=4 bullet points for today:\n{l0Text}",
                tier=ModelTier.L1_OPENGATEWAY,
                model=self.profile.l1Model,
                systemPrompt=self.briefingSystemPrompt,
            )
            if resp.text.strip():
                return resp.text.strip(), True
        except BudgetBlockedError:
            pass
        return l0Text, False

    async def runBriefingTick(
        self, chatId: str, nowUtc: datetime, *, force: bool = False
    ) -> BriefingResult:
        """Send morning briefing once per local date unless suppressed by quiet_hours."""
        if isQuietHours(self.profile, nowUtc):
            return BriefingResult(
                sent=False,
                reason="quiet_hours",
                usedLlm=False,
                text="",
            )

        ref = nowUtc if nowUtc.tzinfo else nowUtc.replace(tzinfo=timezone.utc)
        localDateStr = ref.astimezone(ZoneInfo(self.profile.timezone)).date().isoformat()
        if not force:
            claimed = self.memoryStore.tryClaimBriefingSlot(
                runDate=localDateStr,
                profileName=self.profile.name,
                kind="morning_briefing",
                now=ref,
            )
            if not claimed:
                return BriefingResult(
                    sent=False,
                    reason="already_sent_today",
                    usedLlm=False,
                    text="",
                )

        try:
            text, usedLlm = await self.buildMorningBriefing(nowUtc)
            await self.chatPort.sendMessage(OutgoingMessage(chatId=chatId, text=text))
        except Exception:
            if not force:
                self.memoryStore.releaseBriefingSlot(
                    runDate=localDateStr,
                    profileName=self.profile.name,
                    kind="morning_briefing",
                )
            raise
        self.memoryStore.addEpisode(
            device="hub-scheduler",
            domainTag=self.profile.domainTags[0],
            role="assistant",
            content=text,
            createdAt=nowUtc,
        )
        return BriefingResult(
            sent=True,
            reason="ok",
            usedLlm=usedLlm,
            text=text,
        )

    async def checkUpcomingConflicts(
        self,
        chatId: str,
        nowUtc: datetime,
        *,
        lookaheadHours: int = 24,
        urgent: bool = False,
    ) -> BriefingResult:
        """Detect overlapping upcoming events and alert unless in non-urgent quiet_hours."""
        if not urgent and isQuietHours(self.profile, nowUtc):
            return BriefingResult(sent=False, reason="quiet_hours", usedLlm=False, text="")

        ref = nowUtc if nowUtc.tzinfo else nowUtc.replace(tzinfo=timezone.utc)
        endUtc = ref + timedelta(hours=lookaheadHours)
        events = await self.scheduleService.listAllEvents(ref, endUtc)
        overlaps = findOverlappingPairs(events)
        if not overlaps:
            return BriefingResult(sent=False, reason="no_conflicts", usedLlm=False, text="")

        tz = ZoneInfo(self.profile.timezone)
        lines = ["Schedule Conflict Alert:"]
        for a, b in overlaps:
            aStr = a.startAt.astimezone(tz).strftime("%m-%d %H:%M")
            bStr = b.startAt.astimezone(tz).strftime("%m-%d %H:%M")
            lines.append(f"- {a.title} ({aStr}) overlaps {b.title} ({bStr})")
        msg = "\n".join(lines)
        await self.chatPort.sendMessage(OutgoingMessage(chatId=chatId, text=msg))
        return BriefingResult(sent=True, reason="conflicts_detected", usedLlm=False, text=msg)
