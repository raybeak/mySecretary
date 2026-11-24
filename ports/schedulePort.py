"""SchedulePort protocol for calendar and task synchronization."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class ScheduleEvent:
    """Canonical calendar event across Google Calendar and ICS feeds."""

    externalId: str
    source: str
    title: str
    startAt: datetime
    endAt: datetime
    domainTag: str
    readOnly: bool = False
    location: str = ""


@dataclass(frozen=True)
class TaskItem:
    """Canonical task item synchronized with Google Tasks / Gemini Tasks."""

    externalId: str
    title: str
    dueAt: datetime | None = None
    completed: bool = False
    notes: str = ""


class SchedulePort(Protocol):
    """Port interface for calendar events, conflicts, and tasks."""

    async def listEvents(
        self, startAt: datetime, endAt: datetime
    ) -> list[ScheduleEvent]:
        """List merged events within the requested window."""
        ...

    async def createEvent(self, event: ScheduleEvent) -> ScheduleEvent:
        """Create a mutable calendar event."""
        ...

    async def detectConflicts(
        self, startAt: datetime, endAt: datetime
    ) -> list[ScheduleEvent]:
        """Return overlapping events in the target time window."""
        ...

    async def listTasks(self, includeCompleted: bool = False) -> list[TaskItem]:
        """List tasks from the canonical task store."""
        ...

    async def createTask(self, task: TaskItem) -> TaskItem:
        """Create a task visible in Google Tasks / Gemini."""
        ...

    async def completeTask(self, externalId: str) -> TaskItem:
        """Mark a task completed."""
        ...
