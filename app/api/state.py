"""Runtime bot state tracking, in-memory log buffer, and WebSocket broadcasting."""

from __future__ import annotations

import collections
import logging
from datetime import datetime, timezone
from typing import Any, Literal



from app.api.schemas import BotStatusResponse, LogEntry
from app.config import get_settings

logger = logging.getLogger(__name__)


class BotStateManager:
    """Central store for bot runtime state, action tracking, and counters."""

    def __init__(self) -> None:
        self.status: Literal["idle", "running", "paused", "stopped", "error"] = "idle"
        self.is_running: bool = False
        self.current_action: str | None = None
        self.current_vacancy: str | None = None
        self.started_at: datetime | None = None
        self.last_run: datetime | None = None
        self.next_run: datetime | None = None
        self.error_message: str | None = None

        # Counters for current session
        self.applications_today: int = 0
        self.applications_this_hour: int = 0

        # In-memory log buffer (retains last 500 records)
        self.log_buffer: collections.deque[LogEntry] = collections.deque(maxlen=500)


    def event(self, message: str, level="INFO"):
        self.log_buffer.append(LogEntry(timestamp=datetime.now(timezone.utc).isoformat(),
                                        level=level, message=message))

    def set_running(self, action: str | None = None, vacancy: str | None = None) -> None:
        """Mark bot as running an active task."""
        self.status = "running"
        self.is_running = True
        if self.started_at is None:
            self.started_at = datetime.now(timezone.utc)
        self.current_action = action
        self.current_vacancy = vacancy
        self.error_message = None
        self._notify_state_change()

    def set_idle(self, next_run: datetime | None = None) -> None:
        """Mark bot as idle (waiting for next scheduled interval)."""
        self.status = "idle"
        self.is_running = False
        self.current_action = None
        self.current_vacancy = None
        self.last_run = datetime.now(timezone.utc)
        self.next_run = next_run
        self._notify_state_change()

    def set_stopped(self) -> None:
        """Mark bot as stopped by user."""
        self.status = "stopped"
        self.is_running = False
        self.current_action = None
        self.current_vacancy = None
        self.started_at = None
        self.next_run = None
        self._notify_state_change()

    def set_error(self, message: str) -> None:
        """Mark bot in error state."""
        self.status = "error"
        self.is_running = False
        self.error_message = message
        self.current_action = None
        self.current_vacancy = None
        self._notify_state_change()

    def record_application_sent(self) -> None:
        """Increment live counters."""
        self.applications_today += 1
        self.applications_this_hour += 1

    def to_status_response(self) -> BotStatusResponse:
        """Build status schema response."""
        settings = get_settings()
        uptime = 0
        if self.started_at:
            uptime = int((datetime.now(timezone.utc) - self.started_at).total_seconds())

        return BotStatusResponse(
            status=self.status,
            is_running=self.is_running,
            current_action=self.current_action,
            current_vacancy=self.current_vacancy,
            uptime_seconds=uptime,
            last_run=self.last_run,
            next_run=self.next_run,
            applications_today=self.applications_today,
            applications_this_hour=self.applications_this_hour,
            limits={
                "per_hour": settings.max_applications_per_hour,
                "per_day": settings.max_applications_per_day,
                "min_delay_sec": settings.min_delay_between_applies_sec,
                "interval_min": settings.search_interval_minutes,
            },
            error_message=self.error_message,
        )

    def snapshot(self) -> BotStatusResponse:
        """Alias for to_status_response for backward compatibility."""
        return self.to_status_response()

    @property
    def logs(self) -> list[LogEntry]:
        """Return all log entries currently in memory."""
        return list(self.log_buffer)

    def get_logs(self, limit: int = 100) -> list[LogEntry]:
        """Return the most recent log entries up to limit."""
        return list(self.log_buffer)[-limit:]

    def _notify_state_change(self):
        if self.current_action:
            self.event(self.current_action)


# Scheduler state is private. Only explicit per-user events reach the web panel.
bot_state = BotStateManager()
_states = {}


def user_state(uid: int) -> BotStateManager:
    if uid not in _states:
        _states[uid] = BotStateManager()
    return _states[uid]


def forget_user(uid: int):
    _states.pop(uid, None)
