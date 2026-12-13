# ruff: noqa: RUF001 - the assistant matches Russian questions.
"""Portable, transient read routing before the one canonical conversation Send."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from satori.application.assistant.action_contracts import AssistantIntent
from satori.application.assistant.calendar import CalendarAccessCoordinator
from satori.application.assistant.calendar_chat_lexing import (
    calendar_duration_until,
    parse_calendar_duration,
)
from satori.application.assistant.calendar_planning_source import NativeCalendarRead
from satori.application.assistant.contracts import CalendarGrant, require_utc
from satori.application.assistant.dialogue_contracts import (
    CalendarDialogueAudit,
    CalendarReadProposal,
    GroundedCalendarAnswer,
    SourceInterval,
    _unambiguous_midnight,
)
from satori.application.assistant.dialogue_tools import CalendarDialogueSession
from satori.application.assistant.intents import parse_assistant_intent
from satori.application.assistant.meeting_calendar import MeetingCalendarCheck
from satori.application.assistant.meeting_create import (
    CreateMeeting,
    MeetingActionResult,
    MeetingOffer,
    add_meeting_command,
    confirmed_start,
)
from satori.application.assistant.routing import AssistantReadRoute, route_intent
from satori.application.assistant.source_answer_contracts import SourceTaskRequest, SourceTaskScope


class AssistantReadDenied(ValueError):
    """Metadata-only failure; never contains request or source content."""


@dataclass(frozen=True, slots=True)
class AssistantReadRequest:
    task: SourceTaskRequest
    device_id: str
    deadline_monotonic: float
    channel: Literal["local_ui", "paired_mobile"] = "paired_mobile"
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class CalendarReadBinding:
    """Trusted host injection, never deserialized from a command or phone payload."""

    reads: CalendarAccessCoordinator
    read_events: NativeCalendarRead
    scope: SourceTaskScope
    grant: CalendarGrant
    device_id: str
    require_live: Callable[[], None]
    audit: Callable[[CalendarDialogueAudit], None]
    # The operator must bind a separate selected Telegram chat to this phone and session.
    meeting: Callable[[Callable[[], None]], Awaitable[MeetingCalendarCheck | None]] | None = None
    require_meeting: Callable[[], None] | None = None
    create_meeting: CreateMeeting | None = None

    def require(self, request: AssistantReadRequest) -> None:
        self.require_live()
        scope = request.task.scope
        if (
            request.device_id != self.device_id
            or self.reads.grant != self.grant
            or self.grant.principal != self.reads.principal
            or self.grant.principal.profile_id != scope.profile_id
            or len({resource.provider for resource in self.grant.resources}) != 1
            or self.grant.grant_id != self.scope.generation
            or (scope.identity_id, scope.profile_id, scope.session_id, scope.timezone)
            != (
                self.scope.identity_id,
                self.scope.profile_id,
                self.scope.session_id,
                self.scope.timezone,
            )
        ):
            raise AssistantReadDenied("calendar_read_binding_mismatch")


@dataclass(frozen=True, slots=True)
class AssistantReadResult:
    kind: Literal["conversation", "calendar", "clarification", "unavailable", "meeting_action"]
    answer: GroundedCalendarAnswer | None = None
    clarification: str | None = None
    # This live callback is RAM-only and must fence result/cache delivery as well as I/O.
    require_result: Callable[[], None] | None = None
    meeting: MeetingCalendarCheck | None = None
    action: MeetingActionResult | None = None
    offer_creation: bool = False


class ReadRoutePort(Protocol):
    def __call__(
        self, request: SourceTaskRequest, require_live: Callable[[], None]
    ) -> Awaitable[AssistantReadRoute]: ...


class AssistantReadService:
    """One serialized host lane. Dates/grants/answer semantics remain deterministic.

    Route proposals and source receipts never enter canonical Send or post-response work.
    A failed/ambiguous route fails closed. A host cannot retry a consumed logical request.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float],
        route: ReadRoutePort | None,
        calendar: CalendarReadBinding | None = None,
    ) -> None:
        self._clock, self._monotonic = clock, monotonic
        self._route, self._calendar = route, calendar
        self._attempted: dict[UUID, datetime] = {}
        # The binding owns exactly one device and conversation. Keep only the expiry of
        # the last meeting answer. A follow-up reads both selected sources again.
        self._meeting_context_until: datetime | None = None
        self._offer: MeetingOffer | None = None
        self._closed = False

    def has_calendar(self, device_id: str, capabilities: frozenset[str]) -> bool:
        binding = self._calendar
        if (
            self._closed
            or binding is None
            or device_id != binding.device_id
            or "source.calendar" not in capabilities
        ):
            return False
        try:
            binding.require_live()
            return binding.reads.grant == binding.grant
        except ValueError:
            return False

    def replace_calendar(self, binding: CalendarReadBinding | None) -> None:
        self._meeting_context_until = None
        self._offer = None
        self._calendar = binding

    def close(self) -> None:
        self.replace_calendar(None)
        self._closed = True

    async def execute(
        self,
        request: AssistantReadRequest,
        *,
        require_live: Callable[[], None],
        admit_read: Callable[[], None],
        require_result_live: Callable[[], None],
    ) -> AssistantReadResult:
        task = request.task

        def require_bounds() -> None:
            if (
                self._closed
                or not task.created_at <= require_utc(self._clock()) < task.expires_at
                or self._monotonic() >= request.deadline_monotonic
            ):
                raise AssistantReadDenied("assistant_read_retired")

        def require() -> None:
            require_live()
            require_bounds()

        require()
        if len(self._attempted) >= 4096:
            now = require_utc(self._clock())
            self._attempted = {key: end for key, end in self._attempted.items() if end > now}
        if task.request_id in self._attempted or len(self._attempted) >= 4096:
            raise AssistantReadDenied("assistant_read_already_attempted")
        self._attempted[task.request_id] = task.expires_at
        meeting_check = None
        question = " ".join(task.user_text.casefold().strip(" .!?").split()).replace("ё", "е")
        meeting_request = question in {
            "проверь встречу из telegram",
            "проверь встречу из телеграма",
            "проверь встречу из телеграмма",
            "проверь договоренность из telegram",
            "на какое время мы договорились в выбранном чате",
            "о чем мы договорились в выбранном чате",
        }
        selected = self._calendar
        same_dialogue = (
            selected is not None
            and request.device_id == selected.device_id
            and task.scope.session_id == selected.scope.session_id
        )
        followup = question in {
            "а в это время я свободен",
            "в это время я свободен",
            "а я свободен в это время",
            "а в календаре на это время что-нибудь есть",
            "есть ли пересечения в это время",
        }
        if (
            followup
            and request.channel == "paired_mobile"
            and "source.telegram" in request.capabilities
        ):
            if not (
                same_dialogue
                and self._meeting_context_until
                and require_utc(self._clock()) < self._meeting_context_until
            ):
                return AssistantReadResult(
                    "clarification",
                    clarification=(
                        "Какую встречу проверить? Для выбранного чата напиши "
                        "«Проверь встречу из Telegram»."
                    ),
                )
            meeting_request = True
        # Expired content grants no effect. A final follow-up to this exact read
        # can still prompt for a fresh check without routing it to normal conversation.
        bound_meeting = same_dialogue and self._meeting_context_until is not None
        previous = self._offer if same_dialogue else None
        if previous is not None and self._clock() >= previous.expires_at:
            previous = None
        if same_dialogue:
            self._offer = None
            self._meeting_context_until = None
        directive = " ".join(task.user_text.casefold().strip(" .!").split())
        add, minutes = add_meeting_command(directive)
        preview_minutes = None
        if (
            previous is not None
            and previous.check.change
            and not add
            and (previous.waiting_for_duration or previous.check.change.duration_minutes is None)
        ):
            minutes = parse_calendar_duration(directive)
            if directive.startswith("до ") and previous.check.start is not None:
                minutes = calendar_duration_until(
                    previous.check.day, previous.check.start, directive[3:], previous.check.timezone
                )
            if not previous.waiting_for_duration:
                preview_minutes, minutes = minutes, None
                if preview_minutes is not None:
                    meeting_request = True
        if (
            request.channel == "paired_mobile"
            and (bound_meeting or previous is not None)
            and (add or minutes is not None)
        ):

            def result_live() -> None:
                require_result_live()
                require_bounds()

            return await self._add_meeting(
                request, selected, previous, minutes, require, admit_read, result_live
            )
        intent = parse_assistant_intent(
            task.user_text,
            now=task.created_at,
            timezone=task.scope.timezone,
            request_id=task.request_id,
        )
        if meeting_request:
            selected = self._calendar
            if (
                request.channel != "paired_mobile"
                or selected is None
                or selected.meeting is None
                or selected.require_meeting is None
                or not {"source.telegram", "source.calendar"} <= request.capabilities
            ):
                return AssistantReadResult("unavailable")

            def before_meeting() -> None:
                require()
                if self._calendar is not selected or selected.require_meeting is None:
                    raise AssistantReadDenied("meeting_grant_retired")
                selected.require(request)
                selected.require_meeting()

            before_meeting()
            admit_read()
            async with asyncio.timeout(min(25, request.deadline_monotonic - self._monotonic())):
                meeting_check = await selected.meeting(before_meeting)
            before_meeting()
            if meeting_check is None or meeting_check.timezone != task.scope.timezone:
                return AssistantReadResult("unavailable")
            if preview_minutes is not None and (not previous or previous.check != meeting_check):
                return AssistantReadResult(
                    "clarification",
                    clarification="Договорённость изменилась. Проверь встречу ещё раз.",
                )
            intent = AssistantIntent(
                request_id=task.request_id,
                kind="calendar_agenda",
                timezone=meeting_check.timezone,
                day=meeting_check.day,
            )
        if intent is None and self._route is not None:
            # Separate one-use provider attempt, preserving the logical owner/date/deadline.
            route_request = task.model_copy(update={"request_id": uuid4()})
            route = await self._route(route_request, require)
            require()
            intent = route_intent(task, route)
        if intent is None:
            return AssistantReadResult("conversation")
        if intent.kind == "clarification":
            return AssistantReadResult("clarification", clarification=intent.clarification)
        if (
            intent.kind != "calendar_agenda"
            or self._calendar is None
            or (
                request.channel == "paired_mobile" and "source.calendar" not in request.capabilities
            )
        ):
            return AssistantReadResult("unavailable")
        binding = self._calendar

        def require_calendar() -> None:
            require()
            if self._calendar is not binding:
                raise AssistantReadDenied("calendar_read_retired")
            binding.require(request)
            if meeting_request and binding.require_meeting is not None:
                binding.require_meeting()

        require_calendar()
        assert intent.day is not None
        # The existing coordinator resolves the two civil midnights, including DST bounds.
        zone = ZoneInfo(intent.timezone)
        dialogue = CalendarDialogueSession(
            binding.reads,
            task.scope.session_id,
            clock=self._clock,
            audit=binding.audit,
            channel=request.channel,
        )
        try:
            proposal = CalendarReadProposal(
                proposal_id=uuid4(),
                principal=binding.reads.principal,
                chat_id=task.scope.session_id,
                turn_id=task.request_id,
                kind="agenda",
                day=intent.day,
                timezone=intent.timezone,
                window=SourceInterval(
                    starts_at=_unambiguous_midnight(intent.day, zone),
                    ends_at=_unambiguous_midnight(intent.day + timedelta(days=1), zone),
                ),
            )
            permit = dialogue.consent(
                proposal,
                expires_at=min(
                    task.expires_at,
                    require_utc(self._clock())
                    + timedelta(seconds=request.deadline_monotonic - self._monotonic()),
                ),
            )
            pending = dialogue.prepare(permit, whole_day=True)
            require_calendar()
            if not meeting_request:
                admit_read()
            async with asyncio.timeout(min(30, request.deadline_monotonic - self._monotonic())):
                result = await binding.read_events(pending.request, before_read=require_calendar)
            require_calendar()
            answer = dialogue.accept(pending, result)
            if answer.receipt.status not in {"ok", "empty", "partial"}:
                # Permission denial can correctly revoke the source grant. The generic
                # failure card carries no source payload and needs only host admission.
                require()
                dialogue.clear()
                return AssistantReadResult("unavailable")
            require_calendar()

            def require_result() -> None:
                require_result_live()
                require_bounds()
                if self._calendar is not binding:
                    raise AssistantReadDenied("calendar_read_retired")
                binding.require(request)
                if meeting_request and binding.require_meeting is not None:
                    binding.require_meeting()
                if dialogue.current_answer() != answer:
                    raise AssistantReadDenied("calendar_result_retired")

            require_result()
            if meeting_check is not None and answer.receipt.fresh_until is not None:
                self._meeting_context_until = min(task.expires_at, answer.receipt.fresh_until)
            offer_creation = False
            if (
                meeting_check is not None
                and binding.create_meeting is not None
                and answer.receipt.status in {"ok", "empty"}
                and self._meeting_context_until is not None
            ):
                start = confirmed_start(meeting_check)
                if start is not None and start > self._clock():
                    expires = min(start, self._meeting_context_until, binding.grant.expires_at)
                    if (
                        previous
                        and previous.check == meeting_check
                        and (
                            previous.waiting_for_duration
                            or previous.attempted_duration is not None
                            or previous.preview_duration is not None
                            or preview_minutes is not None
                        )
                    ):
                        # Foreground refresh of the same evidence must neither erase an
                        # outstanding owner decision nor extend its original lifetime.
                        self._offer = replace(
                            previous,
                            expires_at=min(expires, previous.expires_at),
                            preview_duration=preview_minutes or previous.preview_duration,
                        )
                    else:
                        self._offer = MeetingOffer(meeting_check, expires)
                    offer_creation = True
                    if self._offer.preview_duration and meeting_check.change:
                        meeting_check = replace(
                            meeting_check,
                            change=replace(
                                meeting_check.change, duration_minutes=self._offer.preview_duration
                            ),
                        )
            return AssistantReadResult(
                "calendar",
                answer=answer,
                require_result=require_result,
                meeting=meeting_check,
                offer_creation=offer_creation,
            )
        except BaseException:
            dialogue.clear()
            raise

    async def _add_meeting(
        self,
        request: AssistantReadRequest,
        selected: CalendarReadBinding | None,
        previous: MeetingOffer | None,
        minutes: int | None,
        require: Callable[[], None],
        admit_read: Callable[[], None],
        result_live: Callable[[], None],
    ) -> AssistantReadResult:
        if (
            selected is None
            or selected.create_meeting is None
            or selected.meeting is None
            or selected.require_meeting is None
            or not {"source.telegram", "source.calendar"} <= request.capabilities
        ):
            return AssistantReadResult(
                "meeting_action",
                action=MeetingActionResult(
                    "permission_required",
                    "Для записи нужен доступ к выбранному Telegram-диалогу "
                    "и разрешение на запись в конкретный календарь.",
                ),
            )
        if previous is None:
            return AssistantReadResult(
                "clarification",
                clarification="Сначала проверь встречу командой «Проверь встречу из Telegram».",
            )
        offer = previous
        expires = offer.expires_at

        def require_selection() -> None:
            if self._calendar is not selected or selected.require_meeting is None:
                raise AssistantReadDenied("meeting_grant_retired")
            selected.require(request)
            selected.require_meeting()

        def effect_guard() -> None:
            require()
            require_selection()
            if self._clock() >= expires:
                raise AssistantReadDenied("meeting_offer_expired")

        def require_action_result() -> None:
            result_live()
            require_selection()

        effect_guard()
        admit_read()
        try:
            async with asyncio.timeout(min(30, request.deadline_monotonic - self._monotonic())):
                refreshed = await selected.meeting(effect_guard)
                effect_guard()
                if refreshed != offer.check:
                    outcome = MeetingActionResult(
                        "failed",
                        "Договорённость изменилась или не подтверждена. Проверь встречу ещё раз.",
                    )
                else:
                    assert refreshed is not None
                    assert refreshed.change is not None
                    duration = (
                        minutes
                        or offer.attempted_duration
                        or offer.preview_duration
                        or refreshed.change.duration_minutes
                    )
                    if duration is None:
                        self._offer = replace(offer, waiting_for_duration=True)
                        self._meeting_context_until = offer.expires_at
                        return AssistantReadResult(
                            "clarification",
                            clarification="Какую длительность указать для встречи?",
                            require_result=require_action_result,
                        )
                    # On a fresh owner directive, consult the journal. A claimed
                    # attempt may only be looked up, even if its response was lost.
                    self._offer = replace(
                        offer, waiting_for_duration=False, attempted_duration=duration
                    )
                    outcome = await selected.create_meeting(
                        refreshed, duration, offer.attempted_duration is not None, effect_guard
                    )
                    if outcome.status not in {"unknown", "completed"}:
                        self._offer = None
        except (TimeoutError, ValueError):
            outcome = MeetingActionResult(
                "unknown", "Не удалось подтвердить состояние встречи. Проверь её ещё раз."
            )
        require_action_result()
        return AssistantReadResult(
            "meeting_action", action=outcome, require_result=require_action_result
        )
