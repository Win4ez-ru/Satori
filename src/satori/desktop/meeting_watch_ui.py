"""Explicit session permission and the single derived card in ordinary chat."""

# ruff: noqa: RUF001 - Russian UI text.
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from satori.application.assistant.meeting_calendar import MeetingCalendarCheck
from satori.desktop.meeting_watch import WATCH_ZONE, MeetingNotice, quiet_time

if TYPE_CHECKING:
    from satori.desktop.assistant_controller import AssistantController
    from satori.desktop.telegram_runtime import TelegramRuntimeController


class MeetingWatchControls(QWidget):
    def __init__(self, port: TelegramRuntimeController, parent: QWidget) -> None:
        super().__init__(parent)
        self.port = port
        layout = QVBoxLayout(self)
        self.label = QLabel(self)
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.label)
        self.button = QPushButton(self)
        layout.addWidget(self.button)
        self.button.clicked.connect(self._toggle)
        port.changed.connect(self.refresh)
        self.refresh()

    def _toggle(self) -> None:
        if self.port.watch_id:
            self.port.stop_watch()
        else:
            self.port.watch_selected()

    def refresh(self) -> None:
        active = bool(self.port.watch_id)
        self.setVisible(active or (self.port.read_enabled and self.port.reviewed_reply_enabled))
        self.button.setText(
            "Остановить наблюдение" if active else "Следить за встречами в выбранном чате"
        )
        self.label.setText(
            f"Выбран чат «{self.port.watch_title}». "
            if active
            else "Сатори будет замечать новые договорённости только в этом личном чате. "
        )
        self.label.setText(
            self.label.text()
            + "До отключения Telegram, максимум сутки. Карточки в разговоре с 08:00 до 23:00 МСК. "
            "При открытом разговоре и доступном календаре Сатори проверит занятость."
        )


class MeetingWatchCard(QWidget):
    def __init__(
        self,
        port: TelegramRuntimeController,
        assistant: AssistantController,
        available: Callable[[], bool],
        parent: QWidget,
        *,
        idle: Callable[[], bool] = lambda: True,
        chat: Callable[[], str | None] = lambda: None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        super().__init__(parent)
        self.port, self.assistant, self.available, self.clock = port, assistant, available, clock
        self.idle, self.chat = idle, chat
        self.label = QLabel(self)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        self.button = QPushButton("Проверить занятость", self)
        layout = QHBoxLayout(self)
        layout.addWidget(self.label, 1)
        layout.addWidget(self.button)
        self._checked: tuple[str | None, MeetingNotice, str | None] | None = None
        self._calendar_request: UUID | None = None
        self.button.clicked.connect(self.check)
        self.timer = QTimer(self)
        self.timer.setInterval(5000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        port.changed.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        port, now = self.port, self.clock()
        notice = port.watch_notice
        display = (
            port.watch_active
            and notice is not None
            and notice.upcoming(now)
            and not quiet_time(now)
        )
        eligible = display and self.available()
        if self._checked is not None and (
            not eligible
            or not self._calendar_granted()
            or self._checked != (port.watch_id, notice, self.chat())
        ):
            owned_id = self._calendar_request
            self._checked, self._calendar_request = None, None
            current = self.assistant.card
            if owned_id is not None and current is not None and current.request_id == owned_id:
                self.assistant.clear_stale_meeting()
        if not eligible or notice is None:
            self.setVisible(False)
            self.label.clear()
            return
        day, start = notice.slot
        actor = "Ты предлагаешь" if notice.proposed_by_owner else "Собеседник предлагает"
        status = {
            "confirmed": "Вы подтвердили встречу",
            "confirmed_move": "Вы подтвердили перенос",
            "proposed_move": actor + " перенести встречу",
            "cancelled": "Встреча отменена",
            "proposed_cancel": actor + " отменить встречу",
            "unchanged": "Прежняя договорённость в силе",
            "unclear": "Изменение требует уточнения",
        }[notice.status]
        self.label.setText(f"{port.watch_title} · {status}. {day:%d.%m} в {start:%H:%M} МСК.")
        self.setVisible(True)
        comparable = notice.status in {"confirmed", "confirmed_move", "proposed_move", "unchanged"}
        self.button.setVisible(comparable)
        ready = (
            comparable
            and self.idle()
            and self.assistant.calendar.status_projection.can_query_dialogue
        )
        self.button.setEnabled(ready)
        if (
            ready
            and self._checked != (port.watch_id, notice, self.chat())
            and self.assistant.card is None
        ):
            self.check()

    def _calendar_granted(self) -> bool:
        status = self.assistant.calendar.status_projection
        # A grant remains valid while its own query is in flight. The calendar owner
        # checks that exact grant, selection and request on completion.
        return status.can_query_dialogue or (status.busy and status.selected_count > 0)

    def check(self) -> None:
        port, notice = self.port, self.port.watch_notice
        key = port.watch_id
        if (
            not self.available()
            or not self.idle()
            or not self.assistant.calendar.status_projection.can_query_dialogue
            or not port.watch_active
            or notice is None
            or quiet_time(self.clock())
            or notice.status not in {"confirmed", "confirmed_move", "proposed_move", "unchanged"}
            or not notice.upcoming(self.clock())
        ):
            return
        chat_id = self.chat()
        self._checked = (key, notice, chat_id)
        self._calendar_request = None
        day, start = notice.slot
        check = MeetingCalendarCheck(
            day,
            WATCH_ZONE,
            start,
            from_message=True,
            offer_creation=notice.status == "confirmed",
            disputed=notice.status == "proposed_move",
        )
        self.assistant.check_meeting(
            check,
            current=lambda: (
                port.watch_id == key
                and port.watch_active
                and port.watch_notice == notice
                and not quiet_time(self.clock())
                and self.available()
                and self.chat() == chat_id
                and self._calendar_granted()
                and notice.upcoming(self.clock())
            ),
        )
        result = self.assistant.card
        if result is not None:
            self._calendar_request = result.request_id
