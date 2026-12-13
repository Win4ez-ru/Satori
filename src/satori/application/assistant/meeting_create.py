"""One confirmed Telegram invitation and its short-lived calendar creation consent."""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from satori.application.assistant.calendar_chat_lexing import parse_calendar_duration
from satori.application.assistant.meeting_calendar import MeetingCalendarCheck
from satori.application.assistant.schedule_contracts import local_instant


@dataclass(frozen=True, slots=True)
class MeetingActionResult:
    status: Literal["completed", "failed", "unknown", "permission_required"]
    body: str


CreateMeeting = Callable[
    [MeetingCalendarCheck, int, bool, Callable[[], None]], Awaitable[MeetingActionResult]
]


@dataclass(frozen=True, slots=True)
class MeetingOffer:
    check: MeetingCalendarCheck
    expires_at: datetime
    waiting_for_duration: bool = False
    attempted_duration: int | None = None
    preview_duration: int | None = None


def confirmed_start(check: MeetingCalendarCheck) -> datetime | None:
    change = check.change
    if (
        not check.from_message
        or not check.offer_creation
        or check.disputed
        or check.start is None
        or change is None
        or change.status != "confirmed"
        or change.target is not None
        or change.original != change.agreed
        or change.agreed != (check.day, check.start)
        or len(change.evidence) != 2
        or len(set(change.evidence)) != 2
        or not all(change.evidence)
    ):
        return None
    try:
        return local_instant(check.day, check.start, check.timezone).astimezone(UTC)
    except ValueError:
        return None


def add_meeting_command(text: str) -> tuple[bool, int | None]:
    # The whole owner message must be a directive. Quoted, conditional, negated
    # commands and messages that change the start are never write authority.
    match = re.fullmatch(r"добавь(?: встречу)?(?: в календарь)?(?: на (.+))?", text)
    if match is None:
        return False, None
    if match[1] is None:
        return True, None
    minutes = parse_calendar_duration(match[1])
    return minutes is not None, minutes
