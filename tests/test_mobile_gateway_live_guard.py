"""Portable observation admission and cached disclosure; synthetic owners only."""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from uuid import uuid4

import pytest

from satori.desktop.mobile_gateway.contracts import BridgeResult, GatewayFault, ScopeBinding
from tests.test_mobile_gateway_broker import Harness, chat_reply


def source_result(h: Harness, *, guard: Callable[[], None] | None = None) -> BridgeResult:
    call = h.bridge.calls[0]
    data = chat_reply(call.request_id or "")
    data.update(
        {
            "kind": "assistant",
            "text": "",
            "interactionID": None,
            "card": {"type": "calendar", "body": "SYNTHETIC SOURCE SENTINEL"},
        }
    )
    return replace(
        h.bridge.result(data=data),
        guarded_result=True,
        result_guard=guard,
    )


def test_live_checks_do_not_consume_dispatch_and_end_with_callback() -> None:
    h = Harness()
    h.submit()
    call = h.bridge.calls[0]
    assert call.live_guard is not None
    assert call.preflight_guard is not None
    call.live_guard()
    call.live_guard()
    call.preflight_guard()
    assert not h.bridge.effects
    h.bridge.dispatch()
    call.live_guard()
    call.live_guard()
    with pytest.raises(GatewayFault, match="request_id_conflict"):
        call.dispatch_guard()
    h.bridge.finish()
    with pytest.raises(GatewayFault, match="request_id_conflict"):
        call.live_guard()
    assert h.bridge.effects == ["chat"]


@pytest.mark.parametrize("dispatched", [False, True])
@pytest.mark.parametrize("change", ["revoke", "profile", "deadline"])
def test_live_checks_revalidate_before_and_after_dispatch(dispatched: bool, change: str) -> None:
    h = Harness()
    h.submit()
    if dispatched:
        h.bridge.dispatch()
    call = h.bridge.calls[0]
    assert call.live_guard is not None
    if change == "revoke":
        h.revoked = True
        code = "device_revoked"
    elif change == "profile":
        h.scope = ScopeBinding("other-principal", "other-profile", 2)
        code = "profile_changed"
    else:
        h.clock.advance(121)
        code = "deadline_exceeded"
    with pytest.raises(GatewayFault, match=code):
        call.live_guard()
    assert h.bridge.effects == (["chat"] if dispatched else [])


@pytest.mark.parametrize("failure", ["revoked", "expired", "missing"])
def test_guarded_cache_retires_without_replaying_source(failure: str) -> None:
    h = Harness()
    ident = uuid4()
    h.submit(ident)
    allowed = True
    expires_at = h.clock.wall + 30
    checks = []

    def guard() -> None:
        checks.append(h.clock.wall)
        if not allowed or h.clock.wall >= expires_at:
            raise GatewayFault("source_grant_required", 403)

    h.bridge.dispatch()
    h.bridge.callbacks[0](source_result(h, guard=None if failure == "missing" else guard))
    if failure != "missing":
        assert h.broker.reconcile(h.ctx, ident)["state"] == "completed"
        if failure == "revoked":
            allowed = False
        else:
            h.clock.advance(30)
    receipt = h.broker.reconcile(h.ctx, ident)
    assert receipt["state"] == "unknown"
    assert receipt["text"] == ""
    assert receipt["card"] is None
    assert h.submit(ident)["state"] == "unknown"
    assert h.broker.reconcile(h.ctx, ident)["state"] == "unknown"
    assert len(h.bridge.calls) == 1
    assert h.bridge.effects == ["chat"]
    assert "SYNTHETIC SOURCE SENTINEL" not in json.dumps(h.store.writes)
    assert "result_guard" not in json.dumps(h.store.writes)
    if failure != "missing":
        assert len(checks) >= 3


def test_revoked_guard_rejects_before_callback_exposes_source() -> None:
    h = Harness()
    ident = uuid4()
    h.submit(ident)
    h.bridge.dispatch()

    def guard() -> None:
        raise GatewayFault("source_grant_required", 403)

    h.bridge.callbacks[0](source_result(h, guard=guard))
    assert h.broker.reconcile(h.ctx, ident)["state"] == "unknown"
    assert not h.broker._cache
    assert len(h.bridge.calls) == 1


def test_result_callback_runs_outside_lock_and_revalidates_close() -> None:
    h = Harness()
    ident = uuid4()
    h.submit(ident)
    h.bridge.dispatch()
    entered = Event()
    release = Event()

    def guard() -> None:
        entered.set()
        assert release.wait(5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        completion = pool.submit(h.bridge.callbacks[0], source_result(h, guard=guard))
        assert entered.wait(5)
        # If the source check held the broker lock this close could never complete
        # until the source loop returned, recreating the HTTP/owner-loop deadlock.
        closing = pool.submit(h.broker.close)
        try:
            closing.result(timeout=5)
        finally:
            release.set()
        completion.result(timeout=5)
    assert not h.broker._cache


def test_cached_guard_runs_outside_lock_and_rechecks_device_after_yield() -> None:
    h = Harness()
    ident = uuid4()
    h.submit(ident)
    h.bridge.dispatch()
    entered = Event()
    release = Event()
    block = False

    def guard() -> None:
        if block:
            entered.set()
            assert release.wait(5)

    h.bridge.callbacks[0](source_result(h, guard=guard))
    block = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        response = pool.submit(h.broker.reconcile, h.ctx, ident)
        assert entered.wait(5)
        h.revoked = True
        # A different thread can enter the broker while the source owner validates.
        revalidation = pool.submit(h.submit)
        try:
            with pytest.raises(GatewayFault, match="device_revoked"):
                revalidation.result(timeout=5)
        finally:
            release.set()
        with pytest.raises(GatewayFault, match="device_revoked"):
            response.result(timeout=5)
    assert not h.broker._cache
    assert len(h.bridge.calls) == 1
