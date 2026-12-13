"""Operate on the confirmed worker account and the current native selection only."""

import json
import sqlite3
from typing import Any

from satori.application.assistant.telegram_contact_aliases import (
    AliasCommand,
    AliasResult,
    AliasStatus,
    AliasView,
)
from satori.infrastructure.telegram_contacts.aliases import TelegramContactAliases


def manage_alias(engine: Any, store: TelegramContactAliases, packet: dict[str, Any]) -> None:
    command = AliasCommand.model_validate_json(json.dumps(packet))
    if command.request_id in engine.request_ids or len(engine.request_ids) >= 4096:
        raise ValueError("contact_alias_replay")
    engine.request_ids.add(command.request_id)
    status: AliasStatus = "unavailable"
    aliases: tuple[AliasView, ...] = ()
    account = engine.account_id
    now = engine.clock()
    if (
        type(account) is int
        and 0 < account < (1 << 53)
        and engine.account_confirmed
        and engine.auth_state == "authorizationStateReady"
        and not engine.stopped
        and not engine.closing
        and not engine.output_lost
        and not engine.interrupted.is_set()
        and now < engine.session_until
    ):
        try:
            if command.operation == "list":
                status = "listed"
            elif command.operation == "forget" and command.binding_id is not None:
                status = store.forget(account, command.binding_id)
            elif command.operation == "bind":
                selected = engine.selected_chat
                if (
                    command.selection == engine.selected_token
                    and now < engine.grant_until
                    and isinstance(selected, dict)
                    and selected.get("id") == selected.get("user_id")
                    and isinstance(selected.get("title"), str)
                    and command.label is not None
                ):
                    status = store.bind(
                        account, selected["id"], command.label, selected["title"][:160]
                    )
            if status != "unavailable":
                aliases = store.list(account)
        except (OSError, ValueError, sqlite3.Error):
            status = "unavailable"
    if status in {"saved", "removed"}:
        engine.task_extension.invalidate(publish=True)
    engine.event_seq += 1
    result = AliasResult(
        event_seq=engine.event_seq, request_id=command.request_id, status=status, aliases=aliases
    )
    engine.emit_sink(result.model_dump(mode="json"))
