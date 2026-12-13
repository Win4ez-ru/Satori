"""Bound owner consent and durable CalDAV writes. All source events are synthetic."""

# ruff: noqa: RUF001 - Russian owner commands and Telegram invitations.

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from satori.application.assistant.meeting_calendar import MeetingCalendarCheck
from satori.application.assistant.meeting_changes import MeetingChange
from satori.application.assistant.read_service import (
    AssistantReadRequest,
    AssistantReadResult,
    AssistantReadService,
    CalendarReadBinding,
)
from satori.application.assistant.source_answer_contracts import SourceTaskRequest, SourceTaskScope
from satori.desktop.mobile_gateway.contracts import DeviceContext, ScopeBinding
from satori.infrastructure.assistant.caldav_transport import CalDAVResponse
from satori.server.mobile_operator import MobileOperator
from tests.test_caldav_adapter import NOW, WORK, Wire, dav, discovery, props, report, xml

CAPS = frozenset({"source.calendar", "source.telegram", "chat"})
DAY = (NOW + timedelta(days=1)).date()
START = datetime.combine(DAY, datetime.min.time(), UTC).replace(hour=9)


class Host:
    def __init__(
        self,
        path: Path,
        replies: list[CalDAVResponse | Exception],
        scope: SourceTaskScope | None = None,
    ) -> None:
        self.clock = NOW
        self.scope = scope or SourceTaskScope(
            identity_id=uuid4(),
            profile_id=uuid4(),
            session_id=uuid4(),
            generation=uuid4(),
            timezone="UTC",
        )
        self.device = DeviceContext(
            str(uuid4()),
            ScopeBinding("owner", str(self.scope.profile_id), 0),
            CAPS,
            time.time() + 500,
            "test",
        )
        self.wire = Wire(replies)
        slot = DAY, START.time()
        self.check = MeetingCalendarCheck(
            DAY,
            "UTC",
            START.time(),
            from_message=True,
            change=MeetingChange(
                slot, slot, "confirmed", None, True, ("telegram:a", "telegram:b"), "покер"
            ),
        )
        self.source_live = True
        self.telegram_reads = 0
        self.service = AssistantReadService(
            clock=lambda: self.clock, monotonic=time.monotonic, route=None
        )
        self.op = MobileOperator(
            self,  # type: ignore[arg-type]  # fixture runtime owns only these two ports
            path / "gateway",
            timezone="UTC",
            port=0,
            private_bind=None,
            calendar_http=("test", self.wire),
            meeting_selection=self.selection,
            clock=lambda: self.clock,
        )
        self.op.gateway.paired_device = lambda: self.device  # type: ignore[method-assign]

    def operator_identity(self) -> tuple[UUID, UUID]:
        return self.scope.identity_id, self.scope.profile_id

    def operator_session(self, session: UUID, *, timezone: str) -> SourceTaskScope:
        assert session == self.scope.session_id
        assert timezone == "UTC"
        return self.scope

    def set_calendar_read(self, binding: CalendarReadBinding | None) -> None:
        self.service.replace_calendar(binding)

    def selection(
        self,
    ) -> tuple[
        Callable[[Callable[[], None]], Awaitable[MeetingCalendarCheck | None]], Callable[[], None]
    ]:
        def guard() -> None:
            if not self.source_live:
                raise ValueError("telegram_revoked")

        async def meeting(before_read: Callable[[], None]) -> MeetingCalendarCheck:
            before_read()
            self.telegram_reads += 1
            return self.check

        return meeting, guard

    async def select(
        self, *, allow: bool = True, indices: tuple[int, ...] = (1,), target: int | None = None
    ) -> None:
        result = await self.op.execute('{"operation":"calendar-catalog"}')
        args: dict[str, object] = dict(
            operation="calendar-enable",
            catalog_id=result["catalog_id"],
            device_id=self.device.device_id,
            session_id=str(self.scope.session_id),
            indices=list(indices),
            minutes=5,
            with_meeting=True,
        )
        if allow:
            args["allow_meeting_create"] = True
        if target is not None:
            args["create_target_index"] = target
        await self.op.execute(json.dumps(args))

    async def say(
        self, text: str, *, scope: SourceTaskScope | None = None, caps: frozenset[str] = CAPS
    ) -> AssistantReadResult:
        task = SourceTaskRequest(
            request_id=uuid4(),
            scope=scope or self.scope,
            user_text=text,
            sources=("telegram",),
            created_at=self.clock,
            expires_at=self.clock + timedelta(seconds=120),
        )
        admits = []
        result = await self.service.execute(
            AssistantReadRequest(
                task, self.device.device_id, time.monotonic() + 30, capabilities=caps
            ),
            require_live=lambda: None,
            require_result_live=lambda: None,
            admit_read=lambda: admits.append(1),
        )
        assert len(admits) <= 1
        return result


@pytest.mark.parametrize("reply", ["добавь на два часа", "добавь"])
def test_meeting_add_once_across_request_ids_and_restart(tmp_path: Path, reply: str) -> None:
    async def run() -> None:
        host = Host(tmp_path, [*discovery(), xml()])
        await host.select()
        assert (await host.say("Проверь встречу из Telegram")).kind == "calendar"
        if reply == "добавь":
            asked = await host.say(reply)
            assert asked.clarification is not None
            assert "длитель" in asked.clarification.casefold()
        host.wire.responses.extend(
            [
                xml(dav(WORK, props())),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                CalDAVResponse(201, {}, b""),
                CalDAVResponse(200, {}, b"SAVED"),
            ]
        )
        result = await host.say("два часа" if reply == "добавь" else reply)
        assert result.action is not None
        assert result.action.status == "completed"
        assert "11:00" in result.action.body
        sent = [c for c in host.wire.calls if c[0] == "PUT"]
        assert len(sent) == 1
        assert sent[0][2]["If-None-Match"] == "*"
        assert b"DTEND:20261104T110000Z" in host.wire.saved
        # Fresh process, grant, and phone request IDs; journal reconciliation reads the exact event.
        restart = Host(
            tmp_path,
            [*discovery(), xml(), xml(dav(WORK, props())), CalDAVResponse(200, {}, b"SAVED")],
            scope=host.scope,
        )
        restart.wire.saved = host.wire.saved
        await restart.select()
        await restart.say("Проверь встречу из Telegram")
        again = await restart.say("добавь на 120 минут")
        assert again.action is not None
        assert again.action.status == "completed"
        assert [c[0] for c in restart.wire.calls].count("PUT") == 0
        assert restart.wire.calls[-1][1] == sent[0][1]

    asyncio.run(run())


@pytest.mark.parametrize("problem", ["busy", "partial", "changed", "elapsed", "denied", "caps"])
def test_blocked_action_does_not_put(tmp_path: Path, problem: str) -> None:
    async def run() -> None:
        host = Host(tmp_path, [*discovery(), xml()])
        await host.select(allow=problem != "denied")
        await host.say("Проверь встречу из Telegram")
        if problem == "changed":
            assert host.check.change is not None
            host.check = replace(
                host.check, change=replace(host.check.change, evidence=("telegram:c", "telegram:d"))
            )
        if problem == "elapsed":
            host.clock = START + timedelta(seconds=1)
        if problem in {"busy", "partial"}:
            host.wire.responses.extend(
                [xml(dav(WORK, props())), report(status=403) if problem == "partial" else report()]
            )
        result = await host.say(
            "добавь на два часа", caps=frozenset({"source.calendar"}) if problem == "caps" else CAPS
        )
        assert result.kind != "conversation"
        assert not result.action or result.action.status != "completed"
        assert all(c[0] != "PUT" for c in host.wire.calls)
        assert not host.wire.responses

    asyncio.run(run())


def test_second_selected_calendar_blocks_intersection_and_requires_explicit_target(
    tmp_path: Path,
) -> None:
    # Free target, but another selected resource is busy strictly inside the interval.
    from tests.test_caldav_adapter import EVENT, HOME

    second = HOME + "public-personal/"
    both = xml(dav(WORK, props()), dav(second, props()))
    overlap = report(
        EVENT.replace("090000Z", "100000Z").replace("100000Z\r\nSUMMARY", "103000Z\r\nSUMMARY")
    )
    overlap = CalDAVResponse(207, {}, overlap.body.replace(WORK.encode(), second.encode()))

    async def run() -> None:
        host = Host(
            tmp_path,
            [
                *discovery()[:2],
                both,
                *discovery()[:2],
                both,
                xml(),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                overlap,
            ],
        )
        with pytest.raises(ValueError, match="select_one_write_target"):
            await host.select(indices=(1, 2))
        await host.select(indices=(1, 2), target=1)
        await host.say("Проверь встречу из Telegram")
        blocked = await host.say("добавь на 120 минут")
        assert blocked.action is not None
        assert blocked.action.status == "failed"
        assert "PUBLIC SYNTHETIC" in blocked.action.body
        assert [c[1] for c in host.wire.calls if c[0] == "REPORT"] == [WORK, second, WORK, second]
        assert all(c[0] != "PUT" for c in host.wire.calls)

    asyncio.run(run())


@pytest.mark.parametrize("changed", [True, False])
def test_foreground_refresh_keeps_only_same_unexpired_duration_consent(
    tmp_path: Path, changed: bool
) -> None:
    async def run() -> None:
        host = Host(tmp_path, [*discovery(), xml(), xml()])
        await host.select()
        await host.say("Проверь встречу из Telegram")
        asked = await host.say("добавь")
        assert asked.kind == "clarification"
        if changed:
            assert host.check.change is not None
            host.check = replace(
                host.check, change=replace(host.check.change, topic="новая встреча")
            )
        await host.say("Проверь встречу из Telegram")
        if not changed:
            host.wire.responses.extend(
                [
                    xml(dav(WORK, props())),
                    xml(),
                    xml(dav(WORK, props())),
                    xml(),
                    CalDAVResponse(201, {}, b""),
                    CalDAVResponse(200, {}, b"SAVED"),
                ]
            )
        if changed:
            host.wire.responses.append(xml())  # Only preview the newly selected invitation.
        result = await host.say("два часа")
        assert (result.kind == "meeting_action") is (not changed)
        assert len([c for c in host.wire.calls if c[0] == "PUT"]) == (0 if changed else 1)

    asyncio.run(run())


def test_revocation_at_final_transport_guard_blocks_put(tmp_path: Path) -> None:
    async def run() -> None:
        host = Host(
            tmp_path,
            [*discovery(), xml(), xml(dav(WORK, props())), xml(), xml(dav(WORK, props())), xml()],
        )
        await host.select()
        await host.say("Проверь встречу из Telegram")

        def revoke(method: str) -> None:
            if method == "PUT":
                host.source_live = False

        host.wire.on_ready = revoke
        with pytest.raises(ValueError, match="telegram_revoked"):
            await host.say("добавь на час")
        assert all(c[0] != "PUT" for c in host.wire.calls)
        assert not host.wire.responses

    asyncio.run(run())


@pytest.mark.parametrize("when", ["в 09:00 на два часа", "с 09:00 до 11:00"])
def test_agreed_literal_duration_needs_only_owner_add(tmp_path: Path, when: str) -> None:
    from satori.application.assistant.meeting_changes import assess_meeting_change
    from satori.application.assistant.source_answer_contracts import SourceObservation

    async def run() -> None:
        host = Host(
            tmp_path,
            [
                *discovery(),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                CalDAVResponse(201, {}, b""),
                CalDAVResponse(200, {}, b"SAVED"),
            ],
        )
        rows = tuple(
            SourceObservation(
                source="telegram",
                source_ref=ref,
                telegram_chat_index=1,
                telegram_outgoing=is_owner,
                event_at=at,
                observed_at=NOW,
                text=body,
                completeness="complete",
            )
            for ref, is_owner, at, body in (
                (
                    "telegram:a",
                    True,
                    NOW - timedelta(seconds=2),
                    f"Давай на покер завтра {when}?",
                ),
                ("telegram:b", False, NOW - timedelta(seconds=1), "Договорились"),
            )
        )
        change = assess_meeting_change(
            rows, ("telegram:a", "telegram:b"), "UTC", include_initial=True
        )
        assert change is not None
        assert change.duration_minutes == 120
        host.check = replace(host.check, change=change)
        await host.select()
        await host.say("Проверь встречу из Telegram")
        result = await host.say("добавь")
        assert result.action is not None
        assert result.action.status == "completed"
        assert "11:00" in result.action.body

    asyncio.run(run())


@pytest.mark.parametrize("present", [True, False])
def test_after_lost_put_response_immediate_add_only_reconciles(
    tmp_path: Path, present: bool
) -> None:
    async def run() -> None:
        host = Host(
            tmp_path,
            [
                *discovery(),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                TimeoutError(),
                xml(dav(WORK, props())),
                CalDAVResponse(200, {}, b"SAVED") if present else CalDAVResponse(404, {}, b""),
            ],
        )
        await host.select()
        await host.say("Проверь встречу из Telegram")
        uncertain = await host.say("добавь на два часа")
        assert uncertain.action is not None
        assert uncertain.action.status == "unknown"
        retry = await host.say("добавь")
        assert retry.action is not None
        assert retry.action.status == ("completed" if present else "unknown")
        assert [c[0] for c in host.wire.calls].count("PUT") == 1
        assert host.wire.calls[-1][0] == "GET"

    asyncio.run(run())


def test_read_summary_for_agreed_duration_covers_middle_of_interval(tmp_path: Path) -> None:
    from satori.application.assistant.meeting_calendar import meeting_calendar_summary
    from tests.test_caldav_adapter import EVENT

    async def run() -> None:
        mid = EVENT.replace("100000Z", "104500Z").replace("090000Z", "103000Z")
        host = Host(tmp_path, [*discovery(), report(mid)])
        assert host.check.change is not None
        host.check = replace(host.check, change=replace(host.check.change, duration_minutes=120))
        await host.select()
        read = await host.say("Проверь встречу из Telegram")
        assert read.answer is not None
        assert read.meeting is not None
        summary = meeting_calendar_summary(
            read.answer, read.meeting, mobile_create=read.offer_creation
        )
        assert "PUBLIC SYNTHETIC" in summary
        assert "«добавь»" not in summary

    asyncio.run(run())


@pytest.mark.parametrize(
    ("case", "label", "puts"),
    [
        ("busy", "пересеч", 0),
        ("partial", "полностью", 0),
        ("exists", "уже существует", 1),
    ],
)
def test_final_preflight_and_conditional_collision_distinguish_receipts(
    tmp_path: Path,
    case: str,
    label: str,
    puts: int,
) -> None:
    async def run() -> None:
        host = Host(
            tmp_path, [*discovery(), xml(), xml(dav(WORK, props())), xml(), xml(dav(WORK, props()))]
        )
        if case == "exists":
            host.wire.responses.extend([xml(), CalDAVResponse(412)])
        else:
            host.wire.responses.append(report(status=403) if case == "partial" else report())
        await host.select()
        await host.say("Проверь встречу из Telegram")
        result = await host.say("добавь на два часа")
        assert result.action is not None
        assert result.action.status != "completed"
        assert label in result.action.body.casefold()
        if case != "busy":
            assert "пересеч" not in result.action.body
        assert sum(c[0] == "PUT" for c in host.wire.calls) == puts

    asyncio.run(run())


def test_unattached_add_keeps_ordinary_route(tmp_path: Path) -> None:
    async def run() -> None:
        host = Host(tmp_path, [])
        assert (await host.say("добавь")).kind == "conversation"
        assert not host.wire.calls
        assert not host.telegram_reads

    asyncio.run(run())


def test_explicit_end_reply_resolves_only_current_agreed_start(tmp_path: Path) -> None:
    async def run() -> None:
        host = Host(
            tmp_path,
            [
                *discovery(),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                CalDAVResponse(201),
                CalDAVResponse(200, {}, b"SAVED"),
            ],
        )
        await host.select()
        await host.say("Проверь встречу из Telegram")
        await host.say("добавь")
        answer = await host.say("до 11:00")
        assert answer.action is not None
        assert answer.action.status == "completed"
        assert "11:00" in answer.action.body

    asyncio.run(run())


@pytest.mark.parametrize("interrupted_at", ["approve", "dispatch"])
def test_claimless_restart_needs_fresh_consent_and_full_recheck(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupted_at: str,
) -> None:
    from satori.application.assistant.calendar_actions import CalendarActionOwner
    from satori.application.assistant.calendar_actions_contracts import CalendarActionError

    def interrupt(*args: object, **kwargs: object) -> None:
        raise CalendarActionError("calendar_action_store_unavailable")

    async def run() -> None:
        host = Host(tmp_path, [*discovery(), xml(), xml(dav(WORK, props())), xml()])
        await host.select()
        await host.say("Проверь встречу из Telegram")
        with monkeypatch.context() as patch:
            patch.setattr(CalendarActionOwner, interrupted_at, interrupt)
            unknown = await host.say("добавь на два часа")
        assert unknown.action is not None
        assert unknown.action.status == "unknown"
        assert all(c[0] != "PUT" for c in host.wire.calls)
        restart = Host(
            tmp_path,
            [
                *discovery(),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                CalDAVResponse(201),
                CalDAVResponse(200, {}, b"SAVED"),
            ],
            scope=host.scope,
        )
        await restart.select()
        await restart.say("Проверь встречу из Telegram")
        retried = await restart.say("добавь на два часа")
        assert retried.action is not None
        assert retried.action.status == "completed"
        assert sum(c[0] == "PUT" for c in restart.wire.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "invite",
    [
        "Давай на покер через неделю в пятницу в 09:00?",
        "Давай на покер по лондонскому времени завтра в 09:00?",
        "Встретимся через две недели в пятницу в 09:00?",
        "Давай на покер не завтра в 09:00?",
        "Давай в другую пятницу в 19:00?",
        "Давай в любую пятницу в 19:00?",
        "Давай в каждую пятницу в 19:00?",
        "Давай на деловой обед в любой понедельник в 19:00?",
        "Давай на деловой обед через неделю в пятницу в 19:00?",
        "Давай на деловой обед по лондонскому времени завтра в 19:00?",
    ],
)
def test_unsupported_date_or_zone_qualifier_cannot_supply_confirmed_mobile_meeting(
    invite: str,
) -> None:
    from tests.test_meeting_changes import assess, messages

    assert assess(messages((invite, True), ("Договорились", False)), include_initial=True) is None


@pytest.mark.parametrize(
    ("topic", "when"),
    [
        ("покер", "завтра"),
        ("деловой обед", "завтра"),
        ("деловой обед", "в пятницу"),
        ("обсуждение нового проекта", "в пятницу"),
        ("обед с коллегами", "завтра"),
    ],
)
def test_confirmed_topic_survives_read_and_write_eligibility(topic: str, when: str) -> None:
    from satori.application.assistant.meeting_create import confirmed_start
    from tests.test_meeting_changes import assess, messages

    change = assess(
        messages((f"Давай на {topic} {when} в 19:00?", False), ("Договорились", True)),
        include_initial=True,
    )
    assert change is not None
    assert change.topic == topic
    day, clock = change.calendar_slot
    check = MeetingCalendarCheck(day, "Europe/Moscow", clock, from_message=True, change=change)
    assert confirmed_start(check) is not None


def test_duration_reply_previews_before_owner_directive(tmp_path: Path) -> None:
    from satori.server.mobile_projection import _meeting_preview

    async def run() -> None:
        host = Host(tmp_path, [*discovery(), xml(), xml()])
        await host.select()
        request = await host.say("Проверь встречу из Telegram")
        initial = _meeting_preview(request)
        assert initial is not None
        assert initial["availability"] == "duration_needed"
        assert not initial["canAdd"]
        preview = _meeting_preview(await host.say("Два часа"))
        assert preview is not None
        assert preview["availability"] == "free"
        assert preview["canAdd"]
        assert not any(item[0] == "PUT" for item in host.wire.calls)
        host.wire.responses.extend(
            [
                xml(dav(WORK, props())),
                xml(),
                xml(dav(WORK, props())),
                xml(),
                CalDAVResponse(201, {}, b""),
                CalDAVResponse(200, {}, b"SAVED"),
            ]
        )
        done = await host.say("добавь")
        assert done.action is not None
        assert done.action.status == "completed"
        assert sum(item[0] == "PUT" for item in host.wire.calls) == 1

    asyncio.run(run())
