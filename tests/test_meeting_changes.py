"""Source-local chronology and the ordinary Telegram → calendar path."""

# ruff: noqa: RUF001 - literal Russian owner and Telegram input.

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import uuid4

import pytest

from satori.application.assistant.dialogue_contracts import GroundedCalendarAnswer
from satori.application.assistant.meeting_calendar import (
    MeetingCalendarCheck,
    meeting_calendar_summary,
)
from satori.application.assistant.meeting_changes import MeetingChange, assess_meeting_change
from satori.application.assistant.source_answer_contracts import SourceObservation, SourceSearchPlan
from satori.application.assistant.source_task_reads import source_task_window
from tests import test_calendar_dialogue as calendar_fixture
from tests.test_source_answer_desktop import Port, batch
from tests.test_source_answer_desktop import app as app
from tests.test_source_answer_desktop import forbid_external_effects as forbid_external_effects
from tests.test_source_answer_desktop import window as window
from tests.test_telegram_chat_handoff import NoChildProcess

NOW = datetime(2026, 11, 6, 12, tzinfo=UTC)
ZONE = "Europe/Moscow"
INVITE = "Давай на покер в пятницу в 19:00?"
AGREED = ((INVITE, False), ("Договорились!", True))


def messages(*turns: tuple[str, bool], now: datetime = NOW) -> tuple[SourceObservation, ...]:
    return tuple(
        SourceObservation(
            source="telegram",
            source_ref=f"telegram:PUBLIC-{index}",
            telegram_chat_index=1,
            telegram_outgoing=outgoing,
            sender="Ты",
            title="Ты",
            text=text,
            completeness="complete",
            event_at=now + timedelta(minutes=index),
            observed_at=now + timedelta(hours=1),
        )
        for index, (text, outgoing) in enumerate(turns)
    )


def assess(
    rows: tuple[SourceObservation, ...], *, include_initial: bool = False
) -> MeetingChange | None:
    return assess_meeting_change(
        tuple(reversed(rows)), (rows[0].source_ref,), ZONE, include_initial=include_initial
    )


@pytest.mark.parametrize(
    ("changes", "status", "hour"),
    [
        ((("Давай в 20:00?", False),), "proposed_move", 20),
        ((("Давай в 20:00?", False), ("Ок", False)), "proposed_move", 20),
        ((("Давай в 20:00?", False), ("Ок", True), ("Ок", True)), "confirmed_move", 20),
        ((("Лучше в 20:00", True), ("нет, оставим как было", False)), "unchanged", 19),
        ((("Давай отменим встречу?", True),), "proposed_cancel", 19),
        ((("Давай отменим встречу?", True), ("Да", False)), "cancelled", 19),
        ((("Я не приду", False),), "cancelled", 19),
        ((("Нет, отмена", False),), "cancelled", 19),
        ((("Давай отменим?", True), ("Не отменяем", False)), "unchanged", 19),
        ((("Давай в восемь", False), ("Договорились", True)), "unclear", 19),
        ((("Перенесём на 20:00", False), ("Можно, если успею", True)), "proposed_move", 20),
        ((("Давай в 20:00", True), ("Давай в 21:00", False), ("Ок", True)), "confirmed_move", 21),
        ((("Вторая встреча в пятницу в 22:00", True), ("Отмена", False)), "unclear", 19),
    ],
)
def test_only_ordered_scoped_opposite_authors_confirm(
    changes: tuple[tuple[str, bool], ...], status: str, hour: int
) -> None:
    rows = messages(*AGREED, *changes)
    result = assess(rows)
    assert result is not None
    assert result.status == status
    assert result.calendar_slot == (date(2026, 11, 6), time(hour))
    assert result.topic == "покер"
    assert result.original == (date(2026, 11, 6), time(19))


def test_unrelated_citations_unknown_sender_and_same_second_never_prove_a_move() -> None:
    rows = messages(*AGREED, ("Давай в 20:00", False), ("Ок", True))
    assert assess_meeting_change(rows, ("telegram:other",), ZONE) is None
    for unsafe in (
        {"telegram_outgoing": None},
        {"completeness": "partial"},
        {"event_at": rows[-2].event_at},
    ):
        changed = assess((*rows[:-1], rows[-1].model_copy(update=unsafe)))
        assert changed is not None
        assert changed.status == "unclear"
    assert assess((*rows[:-1], rows[-1].model_copy(update={"telegram_chat_index": 2}))) is None


def test_explicit_telegram_reply_confirms_only_the_current_proposal() -> None:
    rows = messages(*AGREED, ("Давай в 20:00?", False), ("Ок", True))
    for index, expected in ((2, "confirmed_move"), (0, "proposed_move")):
        reply = rows[-1].model_copy(update={"telegram_reply_to_ref": rows[index].source_ref})
        result = assess((*rows[:-1], reply))
        assert result is not None
        assert result.status == expected
    wrong_baseline = rows[1].model_copy(update={"telegram_reply_to_ref": "telegram:other"})
    assert assess((rows[0], wrong_baseline, *rows[2:])) is None


def test_initial_permission_cannot_turn_unrelated_information_or_one_author_into_meeting() -> None:
    initial = assess(messages(*AGREED), include_initial=True)
    assert initial is not None
    assert initial.status == "confirmed"
    assert assess(messages(*AGREED)) is None
    assert assess(messages((INVITE, False), ("Ок", False)), include_initial=True) is None
    assert (
        assess(
            messages(("Кино покажут в пятницу в 19:00.", False), ("Ок", True)), include_initial=True
        )
        is None
    )


def test_polite_close_keeps_the_agreement_and_tasks_are_not_meetings() -> None:
    thank_you = assess(messages(*AGREED, ("Спасибо!", False)), include_initial=True)
    assert thank_you is not None
    assert thank_you.status == "confirmed"
    for text in (
        "Давай в пятницу в 19:00 отправим отчёт?",
        "Он написал: Давай на покер в пятницу в 19:00",
    ):
        assert assess(messages((text, False), ("Да", True)), include_initial=True) is None


def test_relative_reschedule_uses_the_proposing_authors_local_day() -> None:
    rows = messages(*AGREED, ("Перенесём на завтра в 20:00", False), ("Ок", True))
    after_local_midnight = datetime(2026, 11, 6, 21, 5, tzinfo=UTC)
    result = assess(
        (
            *rows[:2],
            rows[2].model_copy(update={"event_at": after_local_midnight}),
            rows[3].model_copy(update={"event_at": after_local_midnight + timedelta(minutes=1)}),
        )
    )
    assert result is not None
    assert result.calendar_slot == (date(2026, 11, 8), time(20))


@pytest.mark.parametrize("recent", [False, True])
def test_composer_reports_move_from_both_authors_then_checks_new_slot(
    window: Any, monkeypatch: pytest.MonkeyPatch, recent: bool
) -> None:
    w, _ = window
    w._calendar_identity, w._calendar_provider = str(uuid4()), "PUBLIC-provider:model"
    w.supports_source_answers = True
    w.process = NoChildProcess(w)
    monkeypatch.setattr(w.process, "write", lambda raw: len(raw))
    telegram = Port("telegram")
    w.source_answer._ports = {"mail": Port("mail"), "telegram": telegram}
    w.editor.setPlainText("Посмотри в Telegram, о чём мы с Алексеем договорились на пятницу?")
    w.send()
    request = w.source_answer._request
    assert request is not None
    start, end = source_task_window(request)
    search = SourceSearchPlan(
        status="search",
        telegram_match="peer_dialogue",
        telegram_query="Алексей",
        window_start=start,
        window_end=end,
    )
    w.source_answer.accept_result(
        str(request.request_id),
        "plan",
        {
            "request_id": str(request.request_id),
            "status": "planned",
            "plan": search.model_dump(mode="json"),
        },
    )
    assert telegram.finished is not None
    rows = messages(
        *AGREED,
        ("Давай в субботу в 20:00", False),
        ("Да!", True),
        now=request.created_at - timedelta(minutes=5),
    )
    snapshot = batch(request, search, "telegram").model_copy(
        update={
            "observed_at": request.created_at,
            "items": tuple(
                row.model_copy(update={"observed_at": request.created_at}) for row in rows
            ),
        }
    )
    if recent:
        snapshot = snapshot.model_copy(
            update={
                "coverage": (
                    snapshot.coverage[0].model_copy(
                        update={"status": "partial", "more": True, "detail": "peer_dialogue_recent"}
                    ),
                )
            }
        )
    telegram.finished(snapshot)
    w.source_answer.accept_result(
        str(request.request_id),
        "answer",
        {
            "request_id": str(request.request_id),
            "status": "answered",
            "answer": {
                "verdict": "partial" if recent else "found",
                "citations": [rows[0].source_ref],
                "text": "В пятницу в 19:00.",
            },
        },
    )
    result = w.source_answer.card
    assert result is not None
    assert "обе стороны подтвердили перенос" in result.text.lower()
    w.editor.setPlainText("Это не пересекается с моими планами?")
    w.send()
    check = w.assistant._meeting
    assert isinstance(check, MeetingCalendarCheck)
    assert check.day.weekday() == 5
    assert check.start == time(20)
    assert not check.offer_creation
    telegram.task_account_binding = None
    w.source_answer.tick()
    assert w.assistant._meeting is None


@pytest.fixture
def fixture_agenda() -> calendar_fixture.CalendarDialogueTests:
    fixture = calendar_fixture.CalendarDialogueTests()
    fixture.setUp()
    return fixture


def test_old_event_needs_both_title_and_start_on_fresh_agenda(
    fixture_agenda: calendar_fixture.CalendarDialogueTests,
) -> None:
    fixture = fixture_agenda
    agenda = fixture.proposal(kind="agenda")
    day = agenda.day
    change = MeetingChange(
        (day, time(15)), (day, time(16)), "confirmed_move", (day, time(16)), False, (), "покер"
    )
    check = MeetingCalendarCheck(
        day, agenda.timezone, time(16), from_message=True, offer_creation=False, change=change
    )

    def read(*titles: str) -> GroundedCalendarAnswer:
        events = tuple(fixture.event(15, 17, title) for title in titles)
        return fixture.accept(events, fixture.proposal(kind="agenda"))

    body = meeting_calendar_summary(read("Покер"), check)
    assert "её можно перенести вручную" in body
    assert "пересечений в выбранных календарях нет" in body
    assert "Сейчас эта запись занимает новое время" in body
    assert "Добавить встречу?" not in body
    for titles in (("Другая встреча",), ("Покер", "Покер")):
        assert "можно перенести вручную" not in meeting_calendar_summary(read(*titles), check)
