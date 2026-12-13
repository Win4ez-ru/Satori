"""Telegram's ordinary worker, runtime and desktop card, with a simulated TDLib boundary."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from PySide6.QtWidgets import QWidget

from satori.desktop.assistant_controller import AssistantController
from satori.desktop.meeting_watch import quiet_time
from satori.desktop.meeting_watch_ui import MeetingWatchCard, MeetingWatchControls
from tests.test_source_task_adapters import NOW, peer_message, task_engine
from tests.test_telegram_reply_ui_v1 import app as app
from tests.test_telegram_reply_ui_v1 import controller as controller


def watch_fixture(tmp_path: Path) -> tuple[Any, Any, list[dict[str, Any]], dict[str, Any]]:
    engine, native, _, events = task_engine(tmp_path)
    events.clear()  # the fixture already emitted the worker startup frame
    engine.selected_chat = {"id": 42, "user_id": 42}
    engine.selected_token, engine.grant_until = uuid4().hex, 1800
    command = {
        "v": 6,
        "command": "start",
        "watch_id": uuid4().hex,
        "selected": engine.selected_token,
        "consent": True,
    }
    return engine, native, events, command


def arrival(engine: Any, seq: int, text: str, *, outgoing: bool = False, chat: int = 42) -> None:
    instant = NOW + timedelta(seconds=seq)
    engine.wall = instant.timestamp
    row = peer_message(100 + seq, instant, outgoing=outgoing, text=text)
    row["chat_id"] = chat
    if not outgoing:
        row["sender_id"]["user_id"] = chat
    engine._update(
        {"@type": "updateMessageSendSucceeded" if outgoing else "updateNewMessage", "message": row}
    )


def test_watch_card_roundtrip_without_a_composer_request(controller: Any, tmp_path: Path) -> None:
    port, commands = controller
    engine, native, events, _ = watch_fixture(tmp_path)
    port.state.sequence = engine.event_seq
    engine.selected_token = port.state.selected
    root = QWidget()
    controls = MeetingWatchControls(port, root)
    reads: list[Any] = []
    assistant = SimpleNamespace(
        card=None,
        calendar=SimpleNamespace(status_projection=SimpleNamespace(can_query_dialogue=True)),
        check_meeting=lambda check, *, current: reads.append((check, current)),
    )
    clock = [NOW.replace(hour=20)]  # 23:00 Moscow
    card = MeetingWatchCard(
        port, cast(AssistantController, assistant), lambda: True, root, clock=lambda: clock[0]
    )
    try:
        controls.button.click()
        assert len(commands) == 1
        engine.command(commands.pop())
        port._receive(events.pop())
        assert port.watch_active
        arrival(engine, 1, "Давай на покер в пятницу в 19:00?")
        arrival(engine, 2, "Да", chat=99)
        assert events == []
        arrival(engine, 3, "Договорились", outgoing=True)
        port._receive(events.pop())
        assert port.watch_notice.status == "confirmed"
        assert card.isHidden()
        assert reads == []
        clock[0] = NOW
        card.refresh()
        assert not card.isHidden()
        assert len(reads) == 1
        assert reads[0][0].start.hour == 19
        arrival(engine, 4, "Давай в 20:00")
        port._receive(events.pop())
        assert port.watch_notice.status == "proposed_move"
        assert not reads[0][1]()
        arrival(engine, 5, "Подтверждаю", outgoing=True)
        notice = events.pop()
        assert "покер" not in json.dumps(notice, ensure_ascii=False).lower()
        port._receive(notice)
        assert port.watch_notice.status == "confirmed_move"
        assert "20:00" in card.label.text()
        before = len(reads)
        arrival(engine, 5, "Подтверждаю", outgoing=True)
        assert events == []
        card.refresh()
        assert len(reads) == before
        assert native.calls == []
        controls.button.click()
        engine.command(commands.pop())
        port._receive(events.pop())
        assert card.isHidden()
        assert not engine.meeting_watch.rows
        assert not port.watch_active
    finally:
        card.timer.stop()
        root.close()


@pytest.mark.parametrize(
    "event",
    [
        {"@type": "updateDeleteMessages", "chat_id": 42},
        {"@type": "updateChatHasProtectedContent", "chat_id": 42},
    ],
)
def test_watch_retracts_evidence_when_source_changes(event: dict[str, Any], tmp_path: Path) -> None:
    engine, native, events, command = watch_fixture(tmp_path)
    engine.command(command)
    engine.selected_chat = None  # normal concealment of source tab
    arrival(engine, 1, "Давай на покер в пятницу в 19:00?")
    arrival(engine, 2, "Договорились", outgoing=True)
    assert events[-1]["notice"]["status"] == "confirmed"
    engine._update(event)
    assert events[-1]["type"] == "watch_stopped"
    assert not engine.meeting_watch.rows
    assert native.calls == []


def test_watch_requires_selected_peer_explicit_consent_and_live_session(tmp_path: Path) -> None:
    engine, _, events, command = watch_fixture(tmp_path)
    with pytest.raises(ValueError, match="invalid_watch"):
        engine.command({**command, "consent": False})
    with pytest.raises(ValueError, match="watch_scope_unavailable"):
        engine.command({**command, "selected": uuid4().hex})
    assert not events
    engine.command(command)
    engine.clock = lambda: 2000
    engine.meeting_watch.tick()
    assert events[-1]["type"] == "watch_stopped"
    assert quiet_time(datetime(2026, 1, 1, 4, 59, tzinfo=UTC))
    assert not quiet_time(datetime(2026, 1, 1, 5, tzinfo=UTC))


def test_media_breaks_implicit_agreement_without_stopping_the_selected_chat(tmp_path: Path) -> None:
    engine, _, events, command = watch_fixture(tmp_path)
    engine.command(command)
    engine.selected_chat = None
    arrival(engine, 1, "Давай на покер в пятницу в 19:00?")
    photo = peer_message(102, NOW + timedelta(seconds=2))
    photo["content"] = {"@type": "messagePhoto"}
    engine._update({"@type": "updateNewMessage", "message": photo})
    arrival(engine, 3, "Да", outgoing=True)
    assert [e["type"] for e in events] == ["watch_started"]
    arrival(engine, 4, "Давай на покер в пятницу в 19:00?")
    arrival(engine, 5, "Да", outgoing=True)
    assert events[-1]["notice"]["status"] == "confirmed"


def test_passive_event_stream_does_not_turn_a_deadline_into_a_meeting(tmp_path: Path) -> None:
    engine, _, events, command = watch_fixture(tmp_path)
    engine.command(command)
    arrival(engine, 1, "Давай в пятницу в 19:00 отправим отчёт?")
    arrival(engine, 2, "Да", outgoing=True)
    assert [e["type"] for e in events] == ["watch_started"]
