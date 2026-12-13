"""Calendar pairing is host-opted and owner-selected; no account or source access."""

from pathlib import Path
from typing import cast

import pytest

from satori.desktop.mobile_gateway.auth import AuthOwner
from satori.desktop.mobile_gateway.contracts import (
    DEFAULT_CAPABILITIES,
    SUPPORTED_CAPABILITIES,
    GatewayFault,
    ScopeBinding,
)
from satori.desktop.mobile_gateway.private_store import PrivateStore

SCOPE = ScopeBinding("synthetic-principal", "synthetic-profile", 1)


def owner(store: PrivateStore, *, allowed: frozenset[str] = DEFAULT_CAPABILITIES) -> AuthOwner:
    return AuthOwner(
        store,
        lambda: SCOPE,
        "synthetic-transport",
        clock=lambda: 1_800_000_000.0,
        monotonic=lambda: 100.0,
        allowed_capabilities=allowed,
    )


def test_default_desktop_owner_cannot_issue_calendar_capability(tmp_path: Path) -> None:
    store = PrivateStore(tmp_path / "private")
    try:
        auth = owner(store)
        assert frozenset({"status", "chat", "history", "reminders"}) == DEFAULT_CAPABILITIES
        assert (
            DEFAULT_CAPABILITIES | {"source.calendar", "source.telegram"} == SUPPORTED_CAPABILITIES
        )
        with pytest.raises(GatewayFault, match="forbidden"):
            auth.begin_pairing({"chat", "source.telegram"})
        with pytest.raises(GatewayFault, match="forbidden"):
            auth.begin_pairing({"chat", "source.calendar"})
        with pytest.raises(GatewayFault, match="pairing_closed"):
            auth.pair("000000", "Synthetic phone")
    finally:
        store.close()


def test_host_opt_in_does_not_automatically_grant_calendar(tmp_path: Path) -> None:
    store = PrivateStore(tmp_path / "private")
    try:
        auth = owner(store, allowed=SUPPORTED_CAPABILITIES)
        code = auth.begin_pairing({"chat", "history"})
        paired = auth.pair(code, "Synthetic phone")
        context = auth.authenticate(cast(str, paired["token"]))
        assert context.capabilities == frozenset({"status", "chat", "history"})
        assert "source.calendar" not in cast(list[str], paired["capabilities"])
    finally:
        store.close()


def test_explicit_host_selection_supports_all_finite_capabilities(tmp_path: Path) -> None:
    store = PrivateStore(tmp_path / "private")
    try:
        auth = owner(store, allowed=SUPPORTED_CAPABILITIES)
        code = auth.begin_pairing(SUPPORTED_CAPABILITIES)
        paired = auth.pair(code, "Synthetic phone")
        context = auth.authenticate(cast(str, paired["token"]))
        assert context.capabilities == SUPPORTED_CAPABILITIES
        assert len(cast(list[str], paired["capabilities"])) == len(SUPPORTED_CAPABILITIES)
        auth.revalidate(context)
        restarted = owner(store, allowed=SUPPORTED_CAPABILITIES)
        assert restarted.authenticate(cast(str, paired["token"])) == context
    finally:
        store.close()


def test_narrow_host_policy_rejects_unselected_supported_capabilities(tmp_path: Path) -> None:
    store = PrivateStore(tmp_path / "private")
    try:
        auth = owner(store, allowed=frozenset({"status", "chat", "source.calendar"}))
        with pytest.raises(GatewayFault, match="forbidden"):
            auth.begin_pairing({"history"})
        with pytest.raises(GatewayFault, match="forbidden"):
            auth.begin_pairing({"reminders"})
        code = auth.begin_pairing({"source.calendar"})
        paired = auth.pair(code, "Synthetic phone")
        assert auth.authenticate(cast(str, paired["token"])).capabilities == frozenset(
            {"status", "source.calendar"}
        )
    finally:
        store.close()


def test_persisted_calendar_grant_is_denied_when_host_returns_to_default(tmp_path: Path) -> None:
    store = PrivateStore(tmp_path / "private")
    try:
        auth = owner(store, allowed=SUPPORTED_CAPABILITIES)
        code = auth.begin_pairing({"chat", "source.calendar"})
        paired = auth.pair(code, "Synthetic phone")
        token = cast(str, paired["token"])
        context = auth.authenticate(token)
        store.close()
        store = PrivateStore(tmp_path / "private")
        default_owner = owner(store)
        with pytest.raises(GatewayFault, match="device_revoked"):
            default_owner.authenticate(token)
        with pytest.raises(GatewayFault, match="device_revoked"):
            default_owner.revalidate(context)
    finally:
        store.close()


@pytest.mark.parametrize(
    "invalid",
    [
        {"status", "source.calendar"},
        ["status", "source.calendar"],
        frozenset(),
        frozenset({"chat", "source.calendar"}),
        frozenset({"status", "source.gmail"}),
        frozenset({"status", "*"}),
        frozenset({"status", 1}),
        None,
    ],
)
def test_invalid_host_capability_policy_rejects_before_auth_state_write(
    tmp_path: Path, invalid: object
) -> None:
    store = PrivateStore(tmp_path / "private")
    try:
        with pytest.raises(GatewayFault, match="operation_failed"):
            owner(store, allowed=cast(frozenset[str], invalid))
        assert store.read_json("auth.json") is None
    finally:
        store.close()


def test_saved_capabilities_still_reject_unknown_source_names(tmp_path: Path) -> None:
    store = PrivateStore(tmp_path / "private")
    try:
        auth = owner(store, allowed=SUPPORTED_CAPABILITIES)
        code = auth.begin_pairing({"source.calendar"})
        auth.pair(code, "Synthetic phone")
        state = store.read_json("auth.json")
        assert state is not None
        device = cast(dict[str, object], state["device"])
        device["capabilities"] = ["status", "source.gmail"]
        store.write_json("auth.json", state)
        with pytest.raises(GatewayFault, match="operation_failed"):
            owner(store, allowed=SUPPORTED_CAPABILITIES)
    finally:
        store.close()
