"""Real headless Core and gateway with public, synthetic calendar/provider ports only."""

# ruff: noqa: RUF001 - intentional Russian public test requests and assertions.

import asyncio
import http.client
import json
import re
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from satori.application.assistant.calendar import CalendarAccessCoordinator
from satori.application.assistant.calendar_chat_lexing import resolve_calendar_day
from satori.application.assistant.contracts import (
    CalendarCatalog,
    CalendarDescriptor,
    CalendarFailureReason,
    CalendarOccurrence,
    CalendarReadRequest,
    CalendarReadResult,
    CalendarSourceRef,
    LocalPrincipal,
)
from satori.application.assistant.dialogue_contracts import CalendarDialogueAudit
from satori.application.assistant.read_service import CalendarReadBinding
from satori.application.assistant.source_answer_contracts import SourceTaskScope
from satori.desktop.backend import DesktopBackend, DesktopProviders
from satori.desktop.mobile_gateway.broker import Broker
from satori.desktop.mobile_gateway.contracts import DeviceContext, GatewayFault, ScopeBinding
from satori.server.budget import PriceAssumptions
from satori.server.mobile_bridge import HeadlessMobileBridge
from satori.server.mobile_gateway import LoopbackMobileGateway
from satori.server.openai_runtime import build_openai_settings
from satori.server.provider_attestation import (
    build_budgeted_openai_providers,
)
from satori.server.runtime import HeadlessCommand, HeadlessRuntime
from satori.server.usage import UsageLedger
from tests.fakes import FakeConversationProvider
from tests.test_openai_provider import response_body
from tests.test_server_mobile_bridge import Store, wait_idle
from tests.test_server_runtime import REPOSITORY, prepared

NOW = datetime(2026, 11, 18, 12, tzinfo=UTC)
DAY = date(2026, 11, 22)
ZONE = "Europe/Moscow"
QUESTION = "Что у меня в воскресенье?"
NATURAL_QUESTION = "А в воскресенье стоит что-то?"


@dataclass
class Clock:
    now: datetime = NOW

    def __call__(self) -> datetime:
        return self.now


@dataclass
class CalendarPort:
    clock: Clock
    occurrences: tuple[CalendarOccurrence, ...] = ()
    outcome: Literal["ok", "partial", "permission_denied", "unavailable", "error"] = "ok"
    reason: CalendarFailureReason | None = None
    requests: list[CalendarReadRequest] = field(default_factory=list)
    after_dispatch: Callable[[], None] = lambda: None
    entered: asyncio.Event | None = None
    release: asyncio.Event | None = None

    async def __call__(
        self, request: CalendarReadRequest, *, before_read: Callable[[], None]
    ) -> CalendarReadResult:
        before_read()
        self.requests.append(request)
        self.after_dispatch()
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
        before_read()
        reasons: dict[str, CalendarFailureReason] = {
            "partial": "limit_reached",
            "permission_denied": "permission_denied",
            "unavailable": "provider_unavailable",
            "error": "provider_error",
        }
        return CalendarReadResult(
            request_id=request.request_id,
            observed_at=self.clock(),
            status=self.outcome,
            reason=self.reason or reasons.get(self.outcome),
            occurrences=self.occurrences,
        )


@dataclass
class Fixture:
    root: Path
    providers: DesktopProviders
    first: str
    second: str
    scope: ScopeBinding
    coordinator: CalendarAccessCoordinator
    binding: CalendarReadBinding
    port: CalendarPort
    clock: Clock
    audits: list[CalendarDialogueAudit]
    sources: tuple[CalendarSourceRef, CalendarSourceRef]

    def context(self, *, device: str = "phone-one") -> DeviceContext:
        return DeviceContext(
            device,
            self.scope,
            frozenset({"chat", "history", "status", "source.calendar"}),
            time.time() + 3600,
            "synthetic-transport",
        )

    def runtime(self, *, connected: bool = True) -> HeadlessRuntime:
        return HeadlessRuntime(
            self.root,
            REPOSITORY,
            providers=self.providers,
            calendar_read_binding=self.binding if connected else None,
            assistant_clock=self.clock,
        )

    def bridge(self, runtime: HeadlessRuntime) -> HeadlessMobileBridge:
        return HeadlessMobileBridge(runtime, lambda: self.scope, timezone=ZONE, clock=self.clock)

    def broker(self, bridge: HeadlessMobileBridge) -> Broker:
        return Broker(Store(), bridge, lambda _: None, lambda: self.scope, wait_seconds=0)


def fixture(tmp_path: Path, *, clock: Clock | None = None) -> Fixture:
    root, providers, first, second = prepared(tmp_path)
    backend = DesktopBackend(root, REPOSITORY, providers=providers)
    backend.open()
    identity = UUID(cast(str, backend.status()["identity_id"]))
    asyncio.run(backend.close())
    principal = LocalPrincipal(os_uid=501, profile_id=uuid4(), session_id=uuid4())
    clock = clock or Clock()
    coordinator = CalendarAccessCoordinator(principal, clock=clock)
    sources = (
        CalendarSourceRef(provider="caldav", account_id="PUBLIC", calendar_id="work"),
        CalendarSourceRef(provider="caldav", account_id="PUBLIC", calendar_id="personal"),
    )
    coordinator.accept_catalog(
        CalendarCatalog(
            request_id=uuid4(),
            observed_at=clock(),
            calendars=tuple(
                CalendarDescriptor(source=source, title=source.calendar_id, account_title="PUBLIC")
                for source in sources
            ),
        )
    )
    grant = coordinator.issue(sources)
    port = CalendarPort(clock)
    audits: list[CalendarDialogueAudit] = []
    binding = CalendarReadBinding(
        reads=coordinator,
        read_events=port,
        scope=SourceTaskScope(
            identity_id=identity,
            profile_id=principal.profile_id,
            session_id=UUID(first),
            generation=grant.grant_id,
            timezone=ZONE,
        ),
        grant=grant,
        device_id="phone-one",
        require_live=lambda: None,
        audit=audits.append,
    )
    return Fixture(
        root,
        providers,
        first,
        second,
        ScopeBinding(str(identity), str(principal.profile_id), 0),
        coordinator,
        binding,
        port,
        clock,
        audits,
        sources,
    )


def event(source: CalendarSourceRef, title: str, *, cancelled: bool = False) -> CalendarOccurrence:
    return CalendarOccurrence(
        source=source,
        event_id=title,
        occurrence_id=title,
        title=title,
        starts_at=datetime(2026, 11, 22, 8, tzinfo=UTC),
        ends_at=datetime(2026, 11, 22, 9, tzinfo=UTC),
        timezone=ZONE,
        status="cancelled" if cancelled else "confirmed",
    )


async def submit(
    fx: Fixture,
    bridge: HeadlessMobileBridge,
    owner: Broker,
    *,
    text: str = QUESTION,
    ident: str | None = None,
    context: DeviceContext | None = None,
    session: str | None = None,
) -> tuple[str, dict[str, object]]:
    ident = ident or str(uuid4())
    ctx = context or fx.context()
    owner.submit(ctx, "chat", {"sessionID": session or fx.first, "text": text}, ident)
    await wait_idle(bridge)
    return ident, owner.reconcile(ctx, ident)


async def assert_no_canonical(runtime: HeadlessRuntime, session: str) -> None:
    history = await runtime.execute(HeadlessCommand(operation="history", session_id=session))
    assert history["interactions"] == []


def card(result: dict[str, object]) -> dict[str, object]:
    assert result["state"] == "completed"
    assert result["kind"] == "assistant"
    assert result["interactionID"] is None
    assert result["text"] == ""
    return cast(dict[str, object], result["card"])


def test_gateway_full_agenda_all_day_cancelled_and_retry_never_enters_send(tmp_path: Path) -> None:
    fx = fixture(tmp_path)
    fx.port.occurrences = (
        event(fx.sources[0], "PUBLIC timed one"),
        CalendarOccurrence(
            source=fx.sources[1],
            event_id="PUBLIC all-day",
            occurrence_id="PUBLIC all-day",
            title="PUBLIC all-day",
            all_day_start=DAY - timedelta(days=1),
            all_day_end=DAY + timedelta(days=1),
            timezone=ZONE,
        ),
        event(fx.sources[1], "PUBLIC timed two"),
        CalendarOccurrence(
            source=fx.sources[0],
            event_id="PUBLIC crosses midnight",
            occurrence_id="PUBLIC crosses midnight",
            title="PUBLIC crosses midnight",
            starts_at=datetime(2026, 11, 21, 20, tzinfo=UTC),
            ends_at=datetime(2026, 11, 22, 0, tzinfo=UTC),
            timezone=ZONE,
        ),
        event(fx.sources[0], "PUBLIC cancelled", cancelled=True),
    )

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            ctx = fx.context()
            ident, result = await submit(fx, bridge, owner, context=ctx)
            answer = card(result)
            assert answer["type"] == "calendar"
            assert answer["source"] == "caldav"
            assert datetime.fromisoformat(cast(str, answer["expiresAt"])) <= NOW + timedelta(
                seconds=120
            )
            assert answer["status"] == "completed"
            body = cast(str, answer["body"])
            assert all(
                title in body
                for title in (
                    "PUBLIC timed one",
                    "PUBLIC timed two",
                    "PUBLIC all-day",
                    "PUBLIC crosses midnight",
                )
            )
            assert "21.11 23:00–22.11 03:00" in body
            assert "PUBLIC cancelled" not in body
            assert "только выбранные календари" in body
            request = fx.port.requests[0]
            assert request.starts_at == datetime(2026, 11, 21, 21, tzinfo=UTC)
            assert request.ends_at == datetime(2026, 11, 22, 21, tzinfo=UTC)
            assert request.resources == fx.sources
            repeated = owner.submit(ctx, "chat", {"sessionID": fx.first, "text": QUESTION}, ident)
            assert repeated == result
            assert owner.reconcile(ctx, ident) == result
            assert len(fx.port.requests) == 1
            assert len([item for item in fx.audits if item.event == "receipt_accepted"]) == 1
            await assert_no_canonical(runtime, fx.first)
            assert isinstance(fx.providers.conversation, FakeConversationProvider)
            assert not fx.providers.conversation.requests
            with pytest.raises(GatewayFault, match="forbidden"):
                owner.reconcile(fx.context(device="phone-two"), ident)
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["empty", "partial", "disconnected"])
def test_gateway_distinguishes_empty_partial_and_disconnected(tmp_path: Path, outcome: str) -> None:
    fx = fixture(tmp_path)
    if outcome == "partial":
        fx.port.outcome = "partial"
        fx.port.occurrences = (event(fx.sources[0], "PUBLIC partial event"),)

    async def scenario() -> None:
        runtime = fx.runtime(connected=outcome != "disconnected")
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            _, result = await submit(fx, bridge, owner)
            answer = card(result)
            if outcome == "disconnected":
                assert answer["type"] == "connection_required"
                assert answer["status"] == "permission_required"
                assert not fx.port.requests
            else:
                assert answer["type"] == "calendar"
                assert answer["status"] == outcome
                body = cast(str, answer["body"])
                if outcome == "empty":
                    assert "не найдено" in body
                else:
                    assert "Ответ неполный" in body
                    assert "PUBLIC partial event" in body
                    assert "не найдено" not in body
                assert len(fx.port.requests) == 1
            await assert_no_canonical(runtime, fx.first)
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("mismatch", ["device", "session", "identity", "profile", "grant"])
def test_source_admission_rejects_substitution_before_io(tmp_path: Path, mismatch: str) -> None:
    fx = fixture(tmp_path)
    if mismatch == "identity":
        fx.binding = replace(
            fx.binding, scope=fx.binding.scope.model_copy(update={"identity_id": uuid4()})
        )
    elif mismatch == "profile":
        fx.binding = replace(
            fx.binding, scope=fx.binding.scope.model_copy(update={"profile_id": uuid4()})
        )
    elif mismatch == "grant":
        fx.coordinator.revoke()

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            _, result = await submit(
                fx,
                bridge,
                owner,
                context=fx.context(device="phone-two" if mismatch == "device" else "phone-one"),
                session=fx.second if mismatch == "session" else fx.first,
            )
            assert result["state"] == "unknown"
            assert not fx.port.requests
            await wait_idle(bridge)
            await assert_no_canonical(runtime, fx.first)
            await assert_no_canonical(runtime, fx.second)
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("retire", ["revoke", "expiry"])
def test_cached_calendar_receipt_rechecks_grant_without_replaying(
    tmp_path: Path, retire: str
) -> None:
    fx = fixture(tmp_path)
    fx.port.occurrences = (event(fx.sources[0], "PUBLIC transient event"),)

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            ctx = fx.context()
            ident, result = await submit(fx, bridge, owner, context=ctx)
            assert card(result)["type"] == "calendar"
            if retire == "revoke":
                fx.coordinator.revoke()
            else:
                fx.clock.now += timedelta(seconds=121)
            repeated = owner.reconcile(ctx, ident)
            assert repeated["state"] == "unknown"
            assert repeated["text"] == ""
            assert repeated["card"] is None
            assert (
                owner.submit(ctx, "chat", {"sessionID": fx.first, "text": QUESTION}, ident)
                == repeated
            )
            await wait_idle(bridge)
            assert len(fx.port.requests) == 1
            await assert_no_canonical(runtime, fx.first)
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", ["source_revoke", "device_revoke", "close"])
def test_cancel_during_calendar_io_fences_late_result(tmp_path: Path, cancel: str) -> None:
    fx = fixture(tmp_path)
    fx.port.occurrences = (event(fx.sources[0], "PUBLIC late event"),)

    async def scenario() -> None:
        fx.port.entered, fx.port.release = asyncio.Event(), asyncio.Event()
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        revoked = False

        def authorize(_: DeviceContext) -> None:
            if revoked:
                raise GatewayFault("device_revoked", 401)

        owner = Broker(Store(), bridge, authorize, lambda: fx.scope, wait_seconds=0)
        ident = str(uuid4())
        ctx = fx.context()
        owner.submit(ctx, "chat", {"sessionID": fx.first, "text": QUESTION}, ident)
        await asyncio.wait_for(fx.port.entered.wait(), 2)
        if cancel == "source_revoke":
            fx.coordinator.revoke()
        elif cancel == "device_revoke":
            revoked = True
        else:
            owner.close()
        fx.port.release.set()
        await wait_idle(bridge)
        if cancel == "device_revoke":
            with pytest.raises(GatewayFault, match="device_revoked"):
                owner.reconcile(ctx, ident)
        elif cancel != "close":
            assert owner.reconcile(ctx, ident)["state"] == "unknown"
            await wait_idle(bridge)
        assert len(fx.port.requests) == 1
        assert not any(item.event == "receipt_accepted" for item in fx.audits)
        await assert_no_canonical(runtime, fx.first)
        owner.close()
        await bridge.close()
        await runtime.close()

    asyncio.run(scenario())


def test_ordinary_chat_has_exactly_one_canonical_send(tmp_path: Path) -> None:
    fx = fixture(tmp_path)

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            ctx = fx.context()
            ident, result = await submit(
                fx, bridge, owner, text="Synthetic ordinary greeting.", context=ctx
            )
            assert result["kind"] == "conversation"
            assert result["state"] == "completed"
            assert result["card"] is None
            assert owner.reconcile(ctx, ident) == result
            history = await runtime.execute(
                HeadlessCommand(operation="history", session_id=fx.first)
            )
            interactions = cast(list[dict[str, object]], history["interactions"])
            assert len(interactions) == 1
            assert interactions[0]["user_text"] == "Synthetic ordinary greeting."
            assert isinstance(fx.providers.conversation, FakeConversationProvider)
            assert len(fx.providers.conversation.requests) == 1
            assert not fx.port.requests
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


class RouteHTTP:
    """Public finite Responses fixtures for routing, conversation and existing Core roles."""

    def __init__(self, *, action: Literal["calendar_agenda", "chat"] = "calendar_agenda") -> None:
        self.action = action
        self.requests: list[Mapping[str, Any]] = []
        self.route_requests = self.conversation_requests = 0

    def post_json(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> bytes:
        assert timeout_seconds > 0
        assert max_response_bytes > 0
        self.requests.append(payload)
        if path == "/embeddings":
            return json.dumps(
                {
                    "object": "list",
                    "model": "text-embedding-3-small",
                    "data": [
                        {
                            "object": "embedding",
                            "index": index,
                            "embedding": [1.0] * payload["dimensions"],
                        }
                        for index, _ in enumerate(payload["input"])
                    ],
                    "usage": {"prompt_tokens": 10, "total_tokens": 10},
                }
            ).encode()
        assert path == "/responses"
        schema = payload.get("text", {}).get("format", {}).get("name")
        documents: dict[str, dict[str, object]] = {
            "satori_episode_v1": {
                "schema_version": 1,
                "should_create": False,
                "summary": None,
                "importance": None,
                "confidence": None,
                "evidence": [],
            },
            "satori_semantic_v1": {"schema_version": 1, "claims": []},
            "satori_affect_v2": {"v": 2, "k": ["neutral_social"], "q": 90, "r": ["e"]},
            "satori_relationship_v1": {
                "v": 1,
                "k": ["neutral_contact"],
                "q": 90,
                "r": ["i", "u"],
            },
            "satori_models_v1": {"schema_version": 1, "user_claims": [], "world_claims": []},
            "satori_positions_v1": {"schema_version": 1, "positions": []},
        }
        if "Select an assistant action for the current owner" in json.dumps(payload["input"]):
            self.route_requests += 1
            route: dict[str, str] = {"action": self.action}
            if self.action == "calendar_agenda":
                route["day_literal"] = "в воскресенье"
            text = json.dumps(route, ensure_ascii=False)
        elif schema is not None:
            assert schema in documents
            text = json.dumps(documents[schema])
        else:
            self.conversation_requests += 1
            text = "PUBLIC single conversation reply."
        body = json.loads(response_body(text=text))
        body["model"] = "gpt-6-luna"
        return json.dumps(body).encode()


def test_natural_calendar_question_uses_real_core_route_and_same_read_service(
    tmp_path: Path,
) -> None:
    fx = fixture(tmp_path)
    fx.port.occurrences = (event(fx.sources[0], "PUBLIC semantic calendar event"),)
    http = RouteHTTP()
    ledger = UsageLedger(tmp_path / "usage", clock=fx.clock)
    ledger.configure_period("2026-11", 1_000_000_000)
    settings = build_openai_settings(fx.root, SecretStr("public-fixture-key"))
    providers, attestation = build_budgeted_openai_providers(
        fx.root,
        settings,
        http,
        ledger,
        PriceAssumptions(Decimal(100), NOW - timedelta(days=1), NOW + timedelta(days=1)),
        clock=fx.clock,
    )

    async def scenario() -> None:
        runtime = HeadlessRuntime(
            fx.root,
            REPOSITORY,
            providers=providers,
            runtime_settings=settings,
            provider_attestation=attestation,
            calendar_read_binding=fx.binding,
            assistant_clock=fx.clock,
        )
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            ctx = fx.context()
            ident, result = await submit(fx, bridge, owner, text=NATURAL_QUESTION, context=ctx)
            answer = card(result)
            assert answer["type"] == "calendar"
            assert "PUBLIC semantic calendar event" in cast(str, answer["body"])
            assert len(http.requests) == len(fx.port.requests) == 1
            route_input = json.dumps(http.requests[0]["input"], ensure_ascii=False)
            assert "Select an assistant action" in route_input
            assert NATURAL_QUESTION in route_input
            # No events, persistent self or retrieved context are disclosed to routing.
            assert "PUBLIC semantic calendar event" not in route_input
            assert "PUBLIC" not in route_input
            assert owner.reconcile(ctx, ident) == result
            assert len(http.requests) == len(fx.port.requests) == 1
            await assert_no_canonical(runtime, fx.first)
            assert ledger.snapshot("2026-11").settled_reported_micro_rub > 0
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    try:
        asyncio.run(scenario())
    finally:
        ledger.close()


@pytest.mark.parametrize("outcome", ["permission_denied", "unavailable", "error"])
def test_source_failure_is_unavailable_and_never_an_empty_day(
    tmp_path: Path,
    outcome: Literal["permission_denied", "unavailable", "error"],
) -> None:
    fx = fixture(tmp_path)
    fx.port.outcome = outcome

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            _, result = await submit(fx, bridge, owner)
            answer = card(result)
            assert answer["type"] == "connection_required"
            assert answer["status"] == "permission_required"
            assert "не найдено" not in cast(str, answer["body"])
            assert len(fx.port.requests) == 1
            await assert_no_canonical(runtime, fx.first)
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


def test_partial_unsupported_projection_preserves_received_agenda(tmp_path: Path) -> None:
    fx = fixture(tmp_path)
    fx.port.outcome = "partial"
    fx.port.reason = "unsupported_projection"
    fx.port.occurrences = (event(fx.sources[0], "PUBLIC supported event"),)

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            _, result = await submit(fx, bridge, owner)
            answer = card(result)
            assert answer["status"] == "partial"
            assert "PUBLIC supported event" in cast(str, answer["body"])
            assert "Ответ неполный" in cast(str, answer["body"])
            await assert_no_canonical(runtime, fx.first)
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


def test_long_agenda_has_explicit_partial_wire_projection(tmp_path: Path) -> None:
    fx = fixture(tmp_path)
    fx.port.occurrences = tuple(
        event(fx.sources[index % 2], f"PUBLIC {index:03d} " + "x" * 490) for index in range(100)
    )

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            _, result = await submit(fx, bridge, owner)
            answer = card(result)
            body = cast(str, answer["body"])
            assert answer["status"] == "partial"
            assert len(body) <= 24000
            assert "Ответ неполный" in body
            assert "PUBLIC 000" in body
            assert "PUBLIC 099" not in body
            omission = re.search(r"Не показано событий: (\d+)", body)
            assert omission is not None
            assert body.count("PUBLIC 0") + int(omission.group(1)) == 100
            assert len(fx.port.requests) == 1
            await assert_no_canonical(runtime, fx.first)
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


class LiveClock(Clock):
    def __call__(self) -> datetime:
        return datetime.now(UTC)


def test_actual_loopback_tls_chat_returns_calendar_and_replays_no_source_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = fixture(tmp_path, clock=LiveClock())
    device_id = uuid4()
    # Deterministic synthetic pairing identity lets the trusted host pin one phone at startup.
    # Pairing still creates and validates a real random token through the actual TLS endpoint.
    monkeypatch.setattr("satori.desktop.mobile_gateway.auth.uuid4", lambda: device_id)
    fx.binding = replace(fx.binding, device_id=str(device_id))
    today = fx.clock().astimezone(ZoneInfo(ZONE)).date()
    day = date.fromisoformat(resolve_calendar_day("в воскресенье", anchor_date=today).day)
    start = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=8)
    fx.port.occurrences = (
        CalendarOccurrence(
            source=fx.sources[0],
            event_id="PUBLIC HTTPS",
            occurrence_id="PUBLIC HTTPS",
            title="PUBLIC HTTPS calendar event",
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            timezone=ZONE,
        ),
    )

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        namespace = tmp_path.resolve() / "calendar-gateway"
        gateway = LoopbackMobileGateway(runtime, lambda: fx.scope, namespace, timezone=ZONE, port=0)
        assert gateway.start()
        assert gateway.port is not None
        code = gateway.begin_pairing({"chat", "history", "source.calendar"})

        def request(
            method: str,
            path: str,
            body: dict[str, object] | None = None,
            token: str | None = None,
        ) -> tuple[int, dict[str, Any]]:
            trust = ssl.create_default_context(cafile=str(namespace / "server-cert.pem"))
            connection = http.client.HTTPSConnection(
                "127.0.0.1", gateway.port, context=trust, timeout=5
            )
            headers = {"Accept": "application/json"}
            if token is not None:
                headers["Authorization"] = "Bearer " + token
            content = None if body is None else json.dumps(body).encode()
            if content is not None:
                headers["Content-Type"] = "application/json"
            try:
                connection.request(method, path, body=content, headers=headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        try:
            status, pair = await asyncio.to_thread(
                request, "POST", "/v1/pair", {"code": code, "deviceName": "PUBLIC synthetic phone"}
            )
            assert status == 200
            token = pair["data"]["token"]
            assert pair["data"]["deviceID"] == str(device_id)
            ident = str(uuid4())
            payload: dict[str, object] = {
                "requestID": ident,
                "sessionID": fx.first,
                "text": QUESTION,
            }
            status, result = await asyncio.to_thread(request, "POST", "/v1/chat", payload, token)
            assert status == 200
            async with asyncio.timeout(15):
                while result["data"]["state"] == "pending":
                    await asyncio.sleep(0.01)
                    status, result = await asyncio.to_thread(
                        request, "GET", "/v1/requests/" + ident, None, token
                    )
                    assert status == 200
            answer = card(result["data"])
            assert answer["type"] == "calendar"
            assert answer["source"] == "caldav"
            assert "PUBLIC HTTPS calendar event" in cast(str, answer["body"])
            assert await asyncio.to_thread(request, "POST", "/v1/chat", payload, token) == (
                status,
                result,
            )
            status, history = await asyncio.to_thread(
                request, "GET", "/v1/history?session_id=" + fx.first, None, token
            )
            assert status == 200
            assert history["data"]["messages"] == []
            assert len(fx.port.requests) == 1
            assert isinstance(fx.providers.conversation, FakeConversationProvider)
            assert fx.providers.conversation.requests == []
        finally:
            assert (await gateway.close())["state"] == "closed"

    asyncio.run(scenario())


def test_semantic_chat_route_invokes_one_canonical_send_and_no_calendar_io(tmp_path: Path) -> None:
    fx = fixture(tmp_path)
    http = RouteHTTP(action="chat")
    ledger = UsageLedger(tmp_path / "usage", clock=fx.clock)
    ledger.configure_period("2026-11", 1_000_000_000)
    settings = build_openai_settings(fx.root, SecretStr("public-fixture-key"))
    providers, attestation = build_budgeted_openai_providers(
        fx.root,
        settings,
        http,
        ledger,
        PriceAssumptions(Decimal(100), NOW - timedelta(days=1), NOW + timedelta(days=1)),
        clock=fx.clock,
    )

    async def scenario() -> None:
        runtime = HeadlessRuntime(
            fx.root,
            REPOSITORY,
            providers=providers,
            runtime_settings=settings,
            provider_attestation=attestation,
            calendar_read_binding=fx.binding,
            assistant_clock=fx.clock,
        )
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            ctx = fx.context()
            ident, result = await submit(
                fx, bridge, owner, text="PUBLIC ordinary conversation.", context=ctx
            )
            assert result["kind"] == "conversation"
            assert result["state"] == "completed"
            assert result["text"] == "PUBLIC single conversation reply."
            assert result["card"] is None
            assert http.route_requests == 1
            assert http.conversation_requests == 1
            assert not fx.port.requests
            assert owner.reconcile(ctx, ident) == result
            assert (
                owner.submit(
                    ctx,
                    "chat",
                    {"sessionID": fx.first, "text": "PUBLIC ordinary conversation."},
                    ident,
                )
                == result
            )
            history = await runtime.execute(
                HeadlessCommand(operation="history", session_id=fx.first)
            )
            interactions = cast(list[dict[str, object]], history["interactions"])
            assert len(interactions) == 1
            assert interactions[0]["user_text"] == "PUBLIC ordinary conversation."
            assert interactions[0]["assistant_text"] == "PUBLIC single conversation reply."
            assert http.route_requests == 1
            assert http.conversation_requests == 1
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    try:
        asyncio.run(scenario())
    finally:
        ledger.close()


def test_chat_capability_alone_never_reads_calendar_even_with_host_binding(tmp_path: Path) -> None:
    fx = fixture(tmp_path)
    fx.port.occurrences = (event(fx.sources[0], "PUBLIC forbidden calendar event"),)

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            chat_only = replace(fx.context(), capabilities=frozenset({"status", "chat", "history"}))
            _, result = await submit(fx, bridge, owner, context=chat_only)
            answer = card(result)
            assert answer["type"] == "connection_required"
            assert answer["status"] == "permission_required"
            assert "PUBLIC forbidden calendar event" not in cast(str, answer["body"])
            assert fx.port.requests == []
            await assert_no_canonical(runtime, fx.first)
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


def test_submitted_civil_day_and_expiry_survive_queue_wait_across_midnight(tmp_path: Path) -> None:
    anchor = datetime(2026, 11, 18, 20, 59, 59, tzinfo=UTC)
    fx = fixture(tmp_path, clock=Clock(now=anchor))
    fx.port.occurrences = (
        CalendarOccurrence(
            source=fx.sources[0],
            event_id="PUBLIC tomorrow before midnight",
            occurrence_id="PUBLIC tomorrow before midnight",
            title="PUBLIC original tomorrow event",
            starts_at=datetime(2026, 11, 19, 8, tzinfo=UTC),
            ends_at=datetime(2026, 11, 19, 9, tzinfo=UTC),
            timezone=ZONE,
        ),
    )

    async def scenario() -> None:
        runtime = fx.runtime()
        await runtime.start()
        bridge = fx.bridge(runtime)
        owner = fx.broker(bridge)
        try:
            ctx = fx.context()
            ident = str(uuid4())
            question = "Что у меня завтра?"
            owner.submit(ctx, "chat", {"sessionID": fx.first, "text": question}, ident)
            # The queued command has not run; Moscow crosses midnight before dequeue.
            fx.clock.now = anchor + timedelta(seconds=2)
            await wait_idle(bridge)
            answer = card(owner.reconcile(ctx, ident))
            assert answer["type"] == "calendar"
            assert "19.11.2026" in cast(str, answer["body"])
            assert "PUBLIC original tomorrow event" in cast(str, answer["body"])
            assert len(fx.port.requests) == 1
            read = fx.port.requests[0]
            assert read.starts_at == datetime(2026, 11, 18, 21, tzinfo=UTC)
            assert read.ends_at == datetime(2026, 11, 19, 21, tzinfo=UTC)
            # The task's 120 seconds start at submission, not two seconds later at dequeue.
            fx.clock.now = anchor + timedelta(seconds=120)
            retired = owner.reconcile(ctx, ident)
            assert retired["state"] == "unknown"
            assert retired["card"] is None
            assert retired["text"] == ""
            assert len(fx.port.requests) == 1
            await assert_no_canonical(runtime, fx.first)
        finally:
            owner.close()
            await bridge.close()
            await runtime.close()

    asyncio.run(scenario())


def test_live_server_retains_only_unexpired_attempts_at_capacity(tmp_path: Path) -> None:
    from satori.application.assistant.read_service import (
        AssistantReadDenied,
        AssistantReadRequest,
        AssistantReadService,
    )
    from satori.application.assistant.source_answer_contracts import SourceTaskRequest

    fx = fixture(tmp_path)
    now = NOW
    service = AssistantReadService(
        clock=lambda: now, monotonic=lambda: 10, route=None, calendar=None
    )

    async def scenario() -> None:
        def command() -> AssistantReadRequest:
            return AssistantReadRequest(
                SourceTaskRequest(
                    request_id=uuid4(),
                    scope=fx.binding.scope,
                    user_text="Привет!",
                    sources=("mail",),
                    created_at=now,
                    expires_at=now + timedelta(seconds=120),
                ),
                "public-device",
                130,
            )

        async def issue(request: AssistantReadRequest) -> str:
            result = await service.execute(
                request,
                require_live=lambda: None,
                admit_read=lambda: None,
                require_result_live=lambda: None,
            )
            return result.kind

        nonlocal now
        first = command()
        assert await issue(first) == "conversation"
        with pytest.raises(AssistantReadDenied, match="already_attempted"):
            await issue(first)
        for _ in range(4095):
            await issue(command())
        with pytest.raises(AssistantReadDenied, match="already_attempted"):
            await issue(command())
        now += timedelta(seconds=121)
        with pytest.raises(AssistantReadDenied, match="retired"):
            await issue(first)
        assert await issue(command()) == "conversation"

    asyncio.run(scenario())
