"""Bound server write to one selected calendar, using the existing durable action owner."""

# ruff: noqa: RUF001 - Russian action result text.

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from satori.application.assistant.calendar import CalendarAccessCoordinator, CalendarAccessError
from satori.application.assistant.calendar_actions import CalendarActionOwner
from satori.application.assistant.calendar_actions_contracts import (
    CalendarActionError,
    CalendarActionScope,
    CalendarCreateInput,
    calendar_action_digest,
)
from satori.application.assistant.calendar_admission import calendar_host_admission
from satori.application.assistant.dialogue_tools import occurrence_interval
from satori.application.assistant.meeting_calendar import MeetingCalendarCheck
from satori.application.assistant.meeting_create import MeetingActionResult, confirmed_start
from satori.infrastructure.assistant.caldav import ICloudCalDAVAdapter
from satori.infrastructure.assistant.caldav_transport import CalDAVError
from satori.infrastructure.assistant.calendar_actions_store import SQLiteCalendarActionStore


@dataclass(frozen=True, slots=True)
class MobileMeetingWriter:
    adapter: ICloudCalDAVAdapter
    reads: CalendarAccessCoordinator
    scope: CalendarActionScope
    journal: Path
    clock: Callable[[], datetime]

    async def __call__(
        self,
        check: MeetingCalendarCheck,
        minutes: int,
        retry: bool,
        require: Callable[[], None],
    ) -> MeetingActionResult:
        starts = confirmed_start(check)
        if starts is None or starts <= self.clock() or not 5 <= minutes <= 720:
            return MeetingActionResult("failed", "Время встречи не удалось подтвердить.")
        assert check.change is not None
        ends = starts + timedelta(minutes=minutes)
        # The same invitation has one durable claim, across HTTP requests, grants,
        # restarts, changed durations and devices. Its two references are opaque
        # digests of the selected Telegram account, peer and exact source messages.
        digest = calendar_action_digest(
            ["satori/meeting/v1", str(self.scope.profile_id), *check.change.evidence]
        )
        command = CalendarCreateInput(
            request_id=uuid5(NAMESPACE_URL, digest),
            context_digest=digest,
            title=check.change.topic.capitalize() or "Встреча",
            starts_at=starts,
            ends_at=ends,
            timezone=check.timezone,
        )
        zone = ZoneInfo(check.timezone)
        local_start, local_end = starts.astimezone(zone), ends.astimezone(zone)
        end_format = "%H:%M" if local_start.date() == local_end.date() else "%d.%m в %H:%M"
        interval = f"{local_start:%d.%m в %H:%M} – {local_end.strftime(end_format)}"

        def guard() -> None:
            require()
            if self.clock() >= starts:
                raise ValueError("meeting_elapsed")

        guard()
        with calendar_host_admission(guard):
            try:
                catalog = await self.adapter.action_catalog(self.scope, before_read=guard)
                if (
                    not (catalog.writable and catalog.supports_events and catalog.full_access)
                    or catalog.subscribed
                ):
                    return MeetingActionResult(
                        "permission_required", "Выбранный календарь не разрешает запись."
                    )
                with closing(SQLiteCalendarActionStore(self.journal)) as store:
                    owner = CalendarActionOwner(
                        store, self.adapter, clock=self.clock, real_writes_enabled=True
                    )
                    existing = owner.get(command.request_id, scope=self.scope)
                    if existing is not None and existing.proposal.command != command:
                        return MeetingActionResult(
                            "failed",
                            "Для этой встречи уже принята другая длительность. "
                            "Новую запись не создавала.",
                        )
                    if existing is not None and existing.attempt is not None:
                        record = await owner.reconcile(
                            command.request_id,
                            scope=self.scope,
                            catalog=catalog,
                            precondition_guard=guard,
                        )
                        if record.state == "reconciled_present":
                            return MeetingActionResult(
                                "completed",
                                f"Встреча «{command.title}» уже есть в календаре "
                                f"«{catalog.calendar_title}» {interval}.",
                            )
                        return MeetingActionResult(
                            "unknown",
                            "Календарь не подтвердил прежнюю запись. "
                            "Повторную запись не отправляла.",
                        )
                    if retry and existing is None:
                        return MeetingActionResult(
                            "unknown", "Прежнюю операцию не нашла. Запись не отправляла."
                        )
                    # Every selected calendar must cover the *entire* exact interval,
                    # including an interval that continues past midnight or a DST change.
                    read = self.reads.prepare_read(starts, ends, self.scope.timezone)
                    response = await self.adapter.read_events(read, before_read=guard)
                    guard()
                    snapshot = self.reads.accept_result(read, response)
                    if snapshot.status != "ok":
                        return MeetingActionResult(
                            "failed",
                            "Не удалось проверить весь интервал во всех выбранных календарях.",
                        )
                    if snapshot.occurrences:
                        event = snapshot.occurrences[0]
                        interval_busy = occurrence_interval(event)
                        left = max(starts, interval_busy.starts_at).astimezone(zone)
                        right = min(ends, interval_busy.ends_at).astimezone(zone)
                        return MeetingActionResult(
                            "failed",
                            f"С {left:%H:%M} до {right:%H:%M} уже есть запись "
                            f"«{event.title or '(без названия)'}». "
                            "Встречу не добавила.",
                        )

                    def before_create() -> None:
                        guard()
                        if self.reads.snapshot != snapshot:
                            raise ValueError("meeting_calendar_changed")

                    before_create()
                    proposal = owner.propose(
                        command, scope=self.scope, catalog=catalog, renew_unclaimed=True
                    )
                    approved = owner.approve(
                        command.request_id,
                        proposal.proposal.review_digest,
                        scope=self.scope,
                        catalog=catalog,
                    )
                    assert approved.approval is not None
                    record = await owner.dispatch(
                        command.request_id,
                        approved.approval.approval_id,
                        scope=self.scope,
                        catalog=catalog,
                        precondition_guard=before_create,
                    )
                    if record.state == "created":
                        return MeetingActionResult(
                            "completed",
                            f"Добавила встречу «{command.title}» в календарь "
                            f"«{catalog.calendar_title}» {interval}.",
                        )
                    if record.reason == "calendar_action_incomplete_coverage":
                        return MeetingActionResult(
                            "failed",
                            "При повторной проверке не удалось полностью прочитать календарь.",
                        )
                    if record.reason == "calendar_action_request_conflict":
                        return MeetingActionResult(
                            "unknown",
                            "Запись с этим идентификатором уже существует. "
                            "Её содержимое не подтверждено.",
                        )
                    if record.reason == "calendar_action_interval_busy":
                        return MeetingActionResult(
                            "failed",
                            "При повторной проверке календаря обнаружилось пересечение. "
                            "Встречу не добавила.",
                        )
                    if record.state == "rejected":
                        return MeetingActionResult("failed", "Календарь отклонил запись встречи.")
                    return MeetingActionResult(
                        "unknown",
                        "Результат записи неизвестен. Календарь не подтвердил создание встречи.",
                    )
            except (CalendarActionError, CalendarAccessError, CalDAVError, TimeoutError):
                return MeetingActionResult(
                    "unknown", "Не удалось подтвердить состояние встречи в выбранном календаре."
                )
