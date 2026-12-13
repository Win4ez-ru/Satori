"""Owner-picked contact, ordinary named search, and independent profile/account boundaries."""

# ruff: noqa: RUF001 - synthetic Russian utterances.
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from satori.application.assistant.source_search_anchor import (
    SourceAnchorProjection,
    plan_named_incoming_contact,
)
from satori.application.assistant.telegram_contact_aliases import AliasCommand, AliasResult
from satori.desktop.telegram_alias_ui import TelegramAliasesPanel
from satori.infrastructure.telegram_contacts.aliases import TelegramContactAliases
from tests.test_source_task_adapters import NOW, peer_message, task, task_command, task_engine
from tests.test_telegram_reply_ui_v1 import app as app
from tests.test_telegram_reply_ui_v1 import controller as controller


def alias_command(engine: Any, operation: str, **fields: Any) -> None:
    engine.command({"v": 4, "request_id": uuid4().hex, "operation": operation, **fields})


def test_mapping_reopens_and_is_scoped_to_profile_and_account(tmp_path: Path) -> None:
    profile = uuid4()
    store = TelegramContactAliases(tmp_path, profile)
    assert store.resolve(1, "андреем") is None
    assert not store.path.exists()
    assert store.bind(1, 42, "Андрей", "Public A") == "saved"
    (entry,) = store.list(1)
    fresh = TelegramContactAliases(tmp_path, profile)
    assert fresh.resolve(1, "АНДРЕЕМ".casefold()) == 42
    assert fresh.list(2) == ()
    assert fresh.forget(2, entry.binding_id) == "unavailable"
    assert fresh.resolve(1, "андрей") == 42
    assert TelegramContactAliases(tmp_path, uuid4()).list(1) == ()
    assert fresh.bind(1, 43, "Андреем", "Public B") == "conflict"
    assert fresh.bind(2, 43, "Андрей", "Public B") == "saved"
    assert fresh.forget(1, entry.binding_id) == "removed"
    assert fresh.resolve(1, "андреем") is None
    assert fresh.resolve(2, "андреем") == 43


def test_concurrent_choices_cannot_retarget_owner_label(tmp_path: Path) -> None:
    store = TelegramContactAliases(tmp_path, uuid4())
    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(lambda peer: store.bind(1, peer, "Денис", "Public"), (41, 42)))
    assert sorted(outcomes) == ["conflict", "saved"]
    assert len(store.list(1)) == 1


@pytest.mark.parametrize("protected", [False, True])
def test_selected_alias_and_ordinary_chat_use_stable_private_identity(
    tmp_path: Path, protected: bool
) -> None:
    engine, native, principal, events = task_engine(tmp_path)
    engine.selected_token = uuid4().hex
    engine.selected_chat = {"id": 42, "user_id": 42, "title": "Fixture club"}
    engine.grant_until = 1800
    alias_command(engine, "bind", label="Андрей", selection=engine.selected_token)
    assert events[-1]["status"] == "saved"
    assert "peer" not in events[-1]["aliases"][0]
    assert "account" not in events[-1]["aliases"][0]
    engine.selected_token = engine.selected_chat = None
    native.peer_titles = {42: "Renamed", 43: "Renamed"}
    native.peer_ids = (42, 43)
    native.peer_protected = {42} if protected else set()
    native.peer_rows = [
        peer_message(102, NOW - timedelta(minutes=3)),
        peer_message(101, NOW - timedelta(minutes=4), outgoing=True),
    ]
    request = task(principal)[0].model_copy(
        update={"user_text": "О чём мы с Андреем договорились?", "sources": ("telegram",)}
    )
    plan = plan_named_incoming_contact(
        request,
        (SourceAnchorProjection(ref="owner", kind="current_request", text=request.user_text),),
    )
    assert plan is not None
    assert plan.telegram_query == "Андреем"
    task_command(engine, request, plan)
    methods = [cmd["@type"] for cmd in native.calls]
    assert "searchChatsOnServer" not in methods
    if protected:
        assert methods == ["getChat"]
        assert events[-1]["snapshot"]["items"] == []
    else:
        assert methods == ["getChat", "getUser", "getChatHistory"]
        assert native.calls[-1]["chat_id"] == 42
        assert len(events[-1]["snapshot"]["items"]) == 2


def test_expired_or_changed_selection_cannot_bind(tmp_path: Path) -> None:
    engine, _native, _, events = task_engine(tmp_path)
    token = uuid4().hex
    engine.selected_chat = {"id": 42, "user_id": 42, "title": "Current selection"}
    engine.selected_token, engine.grant_until = token, 999
    alias_command(engine, "bind", label="Anna", selection=token)
    assert events[-1]["status"] == "unavailable"
    engine.grant_until = 1800
    alias_command(engine, "bind", label="Anna", selection=uuid4().hex)
    assert events[-1]["status"] == "unavailable"
    alias_command(engine, "list")
    assert events[-1]["aliases"] == []
    assert not (tmp_path / "telegram-contacts").exists()


def test_settings_drive_alias_worker_and_remove_only_listed_id(controller: Any) -> None:
    host, commands = controller
    panel = TelegramAliasesPanel(host)
    panel.refresh(True)
    panel.toggle.click()
    assert commands[-1]["operation"] == "list"
    entry = {"binding_id": str(uuid4()), "label": "Саша", "title": "Fixture club"}

    def reply(status: str, aliases: list[dict[str, str]]) -> None:
        assert host.state is not None
        host._receive(
            {
                "v": 4,
                "request_id": commands[-1]["request_id"],
                "event_seq": host.state.sequence + 1,
                "status": status,
                "aliases": aliases,
            }
        )
        panel.refresh(True)

    reply("listed", [])
    panel.edit.setText("Саша")
    panel.save_button.click()
    assert commands[-1]["selection"] == host.state.selected
    assert commands[-1]["label"] == "Саша"
    reply("saved", [entry])
    assert "Fixture club" in panel.names.currentText()
    assert panel.edit.text() == ""
    panel.delete_button.click()
    assert commands[-1]["binding_id"] == entry["binding_id"]
    reply("removed", [])
    assert panel.names.count() == 0
    assert not host.manage_alias("forget", binding_id=uuid4())
    host.state.clear_selection()
    host.state.clear_catalog()
    assert host.manage_alias("list")
    pending = commands[-1]["request_id"]
    host.conceal()
    host.set_foreground(True)
    host._receive(
        {
            "v": 4,
            "request_id": pending,
            "event_seq": host.state.sequence + 1,
            "status": "listed",
            "aliases": [entry],
        }
    )
    assert host.alias_result is None
    panel.refresh(False)
    assert not panel.toggle.isChecked()


def test_alias_management_wire_excludes_extra_source_material() -> None:
    with pytest.raises(ValidationError):
        AliasCommand.model_validate({"request_id": uuid4().hex, "operation": "list", "chat_id": 42})
    with pytest.raises(ValidationError):
        AliasCommand(
            request_id=uuid4().hex, operation="forget", binding_id=UUID(int=1), selection="x"
        )
    with pytest.raises(ValidationError):
        AliasResult.model_validate(
            {
                "event_seq": 1,
                "request_id": uuid4().hex,
                "status": "saved",
                "aliases": (),
                "text": "message",
            }
        )
