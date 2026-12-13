"""Only directly authored, delivered messages can confirm a meeting."""

from datetime import timedelta
from pathlib import Path

import pytest

from satori.application.assistant.source_answer_contracts import SourceTaskSnapshot
from tests.test_meeting_watch import arrival, watch_fixture
from tests.test_source_task_adapters import (
    NOW,
    agreement_request,
    peer_message,
    peer_plan,
    task,
    task_command,
    task_engine,
)


@pytest.mark.parametrize(
    "metadata",
    [
        {"scheduling_state": {"@type": "messageSchedulingStateSendWhenOnline"}},
        {"is_from_offline": True},
        {"import_info": {"sender_name": "Fixture"}},
        {"via_bot_user_id": 87},
        {"sender_business_bot_user_id": 87},
        {"guest_bot_caller_id": {"@type": "messageSenderUser", "user_id": 42}},
    ],
)
def test_automatic_acknowledgement_breaks_both_meeting_paths(
    tmp_path: Path, metadata: dict[str, object]
) -> None:
    engine, _, events, command = watch_fixture(tmp_path)
    engine.command(command)
    arrival(engine, 1, "Давай на покер в пятницу в 19:00?")
    now = NOW + timedelta(seconds=2)
    engine.wall = now.timestamp
    automatic = peer_message(99999, now, outgoing=True, text="Да")
    automatic.update(metadata)
    engine._update({"@type": "updateNewMessage", "message": automatic})
    arrival(engine, 3, "Да", outgoing=True)
    assert [frame["type"] for frame in events] == ["watch_started"]
    arrival(engine, 4, "Давай на покер в пятницу в 20:00?")
    arrival(engine, 5, "Да", outgoing=True)
    assert events[-1]["notice"]["status"] == "confirmed"
    assert not events[-1]["notice"]["proposed_by_owner"]

    reader, native, principal, result = task_engine(tmp_path)
    request, base = task(principal)
    request = agreement_request(request, "Алексей")
    plan = peer_plan(base, "Алексей", dialogue=True)
    native.peer_ids = (42,)
    native.peer_titles = {42: "Алексей"}
    automatic = peer_message(103, NOW - timedelta(minutes=1), outgoing=True, text="Договорились")
    automatic.update(metadata)
    native.peer_rows = [
        automatic,
        peer_message(102, NOW - timedelta(minutes=2), text="Давай на покер в пятницу в 19:00?"),
        peer_message(101, plan.window_start - timedelta(seconds=1)),
    ]
    task_command(reader, request, plan)
    snapshot = SourceTaskSnapshot.model_validate(result[-1]["snapshot"], strict=False)
    assert [item.telegram_outgoing for item in snapshot.items] == [False]
    assert snapshot.coverage[0].detail == "peer_dialogue_incomplete"


def test_stale_automatic_delivery_cannot_invalidate_new_human_agreement(tmp_path: Path) -> None:
    engine, _, events, command = watch_fixture(tmp_path)
    engine.command(command)
    arrival(engine, 1, "Давай на покер в пятницу в 19:00?", outgoing=True)
    stale = peer_message(99999, NOW - timedelta(days=1), outgoing=True, text="Да")
    stale["via_bot_user_id"] = 85
    engine._update({"@type": "updateNewMessage", "message": stale})
    arrival(engine, 2, "Да")
    assert events[-1]["notice"]["status"] == "confirmed"
    assert events[-1]["notice"]["proposed_by_owner"]
