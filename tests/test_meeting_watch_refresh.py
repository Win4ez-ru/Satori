"""Exercise the real calendar task card across quiet hours, expiry, and conversation changes."""

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

from PySide6.QtWidgets import QWidget

from satori.desktop.assistant_controller import AssistantController
from satori.desktop.calendar_controller import CalendarController
from satori.desktop.meeting_watch import MeetingNotice
from satori.desktop.meeting_watch_ui import MeetingWatchCard
from satori.desktop.reminder_controller import ReminderController
from tests.test_assistant_dispatch import CalendarDouble, intent
from tests.test_telegram_reply_ui_v1 import app as app
from tests.test_telegram_reply_ui_v1 import controller as controller


class Calendar(CalendarDouble):
    busy = False

    @property
    def status_projection(self) -> SimpleNamespace:
        return SimpleNamespace(
            can_query_dialogue=self.available and not self.busy,
            status_text="Connected",
            busy=self.busy,
            selected_count=int(self.available),
        )


def test_watch_owns_only_its_calendar_card_and_resumes_after_quiet_hours(controller: Any) -> None:
    port, _ = controller
    root = QWidget()
    calendar = Calendar()
    clock = [datetime(2026, 11, 27, 19, 59, tzinfo=UTC)]  # 22:59 Moscow
    session = ["first"]
    idle = [True]
    assistant = AssistantController(
        cast(CalendarController, calendar), cast(ReminderController, None), clock=lambda: clock[0]
    )
    slot = date(2026, 11, 28), time(19)
    port.watch_id, port.watch_active = uuid4().hex, True
    port.watch_notice = MeetingNotice(
        status="confirmed", agreed=slot, original=slot, target=None, proposed_by_owner=False
    )
    card = MeetingWatchCard(
        port,
        assistant,
        lambda: True,
        root,
        clock=lambda: clock[0],
        chat=lambda: session[0],
        idle=lambda: idle[0],
    )
    try:
        assert len(calendar.proposals) == 1
        first = assistant.card
        assert first is not None
        calendar.busy = True
        card.refresh()
        assert assistant.card is first
        calendar.busy = False
        clock[0] += timedelta(minutes=1)
        card.refresh()
        assert assistant.card is None
        assert card.isHidden()
        clock[0] = datetime(2026, 11, 28, 5, tzinfo=UTC)
        card.refresh()
        assert len(calendar.proposals) == 2
        card.refresh()
        assert len(calendar.proposals) == 2
        session[0] = "second"
        idle[0] = False
        card.refresh()
        assert assistant.card is None
        assert len(calendar.proposals) == 2
        idle[0] = True
        card.refresh()
        assert len(calendar.proposals) == 3
        assistant.dispatch(intent("clarification", clarification="Owner's other task"))
        other = assistant.card
        assert other is not None
        clock[0] = datetime(2026, 11, 28, 16, tzinfo=UTC)  # meeting has started
        card.refresh()
        assert assistant.card is other
        assert card.isHidden()
    finally:
        card.timer.stop()
        root.close()


def test_revoked_calendar_and_replaced_notice_release_only_current_watch_result(
    controller: Any,
) -> None:
    port, _ = controller
    root = QWidget()
    calendar = Calendar()
    now = datetime(2026, 11, 27, 12, tzinfo=UTC)
    assistant = AssistantController(
        cast(CalendarController, calendar), cast(ReminderController, None), clock=lambda: now
    )
    slot = date(2026, 11, 28), time(19)
    port.watch_id, port.watch_active = uuid4().hex, True
    port.watch_notice = MeetingNotice(
        status="confirmed", agreed=slot, original=slot, target=None, proposed_by_owner=False
    )
    card = MeetingWatchCard(port, assistant, lambda: True, root, clock=lambda: now)
    try:
        assert len(calendar.proposals) == 1
        calendar.available = False
        card.refresh()
        assert assistant.card is None
        assert not card.button.isEnabled()
        calendar.available = True
        port.watch_notice = port.watch_notice.model_copy(
            update={"status": "confirmed_move", "target": (slot[0], time(20))}
        )
        card.refresh()
        assert len(calendar.proposals) == 2
        assert assistant.card is not None
        port.watch_active = False
        card.refresh()
        assert assistant.card is None
    finally:
        card.timer.stop()
        root.close()
