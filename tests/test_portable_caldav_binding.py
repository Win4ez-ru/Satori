"""Portable read binding uses the actual CalDAV adapter with a public fake DAV wire."""

import asyncio
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from satori.application.assistant.calendar_admission import calendar_host_admission
from satori.application.assistant.calendar_planning_contracts import CalendarPlanningError
from satori.application.assistant.dialogue_contracts import CalendarDialogueAudit
from satori.application.assistant.read_service import (
    AssistantReadRequest,
    AssistantReadService,
    CalendarReadBinding,
)
from satori.application.assistant.source_answer_contracts import SourceTaskRequest
from tests.test_caldav_adapter import NOW, Wire, discovery, report
from tests.test_caldav_calendar_host import host, select


def request(binding: CalendarReadBinding) -> AssistantReadRequest:
    return AssistantReadRequest(
        task=SourceTaskRequest(
            request_id=uuid4(),
            scope=binding.scope,
            user_text="Что у меня завтра?",  # noqa: RUF001 - exact Russian intake fixture.
            sources=("mail",),
            created_at=NOW,
            expires_at=NOW + timedelta(seconds=120),
        ),
        device_id=binding.device_id,
        capabilities=frozenset({"source.calendar"}),
        deadline_monotonic=asyncio.get_running_loop().time() + 120,
    )


def test_selected_host_binding_returns_transient_caldav_agenda_and_retires_on_revoke(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        wire = Wire([*discovery(), report()])
        value = host(tmp_path, wire)
        audits: list[CalendarDialogueAudit] = []
        admitted: list[str] = []
        try:
            target = await select(value)
            binding = value.read_binding(device_id="public-device", audit=audits.append)
            service = AssistantReadService(
                clock=lambda: NOW,
                monotonic=asyncio.get_running_loop().time,
                route=None,
                calendar=binding,
            )
            operation = request(binding)
            with calendar_host_admission(lambda: None):
                result = await service.execute(
                    operation,
                    require_live=lambda: None,
                    admit_read=lambda: admitted.append("read"),
                    require_result_live=lambda: None,
                )
            assert result.kind == "calendar"
            assert result.answer is not None
            answer = result.answer
            assert answer.receipt.status == "ok"
            assert answer.receipt.source_kind == "caldav"
            assert answer.receipt.resources == (target,)
            assert answer.receipt.turn_id == operation.task.request_id
            assert answer.receipt.chat_id == binding.scope.session_id
            assert answer.receipt.retention == "transient_no_canonical_or_learning"
            assert answer.receipt.revision_kind == "snapshot_only_no_server_sync_claim"
            assert len(answer.agenda) == 1
            assert answer.agenda[0].title == "PUBLIC SYNTHETIC"
            assert answer.agenda[0].starts_at == NOW + timedelta(days=1)
            assert answer.tts_eligible is False
            assert admitted == ["read"]
            assert [call[0] for call in wire.calls] == ["PROPFIND"] * 3 + ["REPORT"]
            assert [item.event for item in audits] == [
                "consent_issued",
                "read_prepared",
                "receipt_accepted",
            ]
            assert result.require_result is not None
            result.require_result()
            value.revoke()
            with pytest.raises(CalendarPlanningError, match="calendar_read_scope_unavailable"):
                result.require_result()
            assert len(wire.calls) == 4
        finally:
            value.close()

    asyncio.run(scenario())


def test_revoked_host_binding_stops_before_calendar_http(tmp_path: Path) -> None:
    async def scenario() -> None:
        wire = Wire([*discovery(), report()])
        value = host(tmp_path, wire)
        admitted: list[str] = []
        try:
            await select(value)
            binding = value.read_binding(device_id="public-device", audit=lambda _: None)
            service = AssistantReadService(
                clock=lambda: NOW,
                monotonic=asyncio.get_running_loop().time,
                route=None,
                calendar=binding,
            )
            value.revoke()
            with (
                calendar_host_admission(lambda: None),
                pytest.raises(CalendarPlanningError, match="calendar_read_scope_unavailable"),
            ):
                await service.execute(
                    request(binding),
                    require_live=lambda: None,
                    admit_read=lambda: admitted.append("read"),
                    require_result_live=lambda: None,
                )
            assert admitted == []
            assert [call[0] for call in wire.calls] == ["PROPFIND"] * 3
            assert len(wire.responses) == 1
        finally:
            value.close()

    asyncio.run(scenario())
