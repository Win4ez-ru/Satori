"""Portable capability checks use public fake HTTP and the real existing ledger."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from satori.core.conversation import ProviderUnavailable
from satori.desktop.backend import DesktopBackend, DesktopBackendError
from satori.server.budget import PriceAssumptions
from satori.server.openai_runtime import OpenAIRuntimeConfigurationError, build_openai_settings
from satori.server.provider_attestation import (
    OpenAIProviderAttestation,
    build_budgeted_openai_providers,
)
from satori.server.usage import AttemptSpec, Model, Provider, Role, UsageLedger
from tests.test_desktop_openai_runtime import PublicHTTP
from tests.test_openai_provider import provider_request
from tests.test_server_openai_runtime import build
from tests.test_server_runtime import REPOSITORY, prepared

NOW = datetime(2026, 11, 18, 12, tzinfo=UTC)


def test_portable_factory_enables_exact_backend_without_desktop_owner_and_accounts_once(
    tmp_path: Path,
) -> None:
    root = tmp_path / "profile"
    root.mkdir(mode=0o700)
    settings = build_openai_settings(root, SecretStr("public-fixture-key"))
    ledger = UsageLedger(tmp_path / "usage", clock=lambda: NOW)
    ledger.configure_period("2026-11", 1_000_000_000)
    client = PublicHTTP()
    lifecycle: list[str] = []
    prices = PriceAssumptions(Decimal(100), NOW - timedelta(days=1), NOW + timedelta(days=1))
    providers, attestation = build_budgeted_openai_providers(
        root,
        settings,
        client,
        ledger,
        prices,
        clock=lambda: NOW,
        on_enter=lambda: lifecycle.append("enter"),
        on_exit=lambda: lifecycle.append("exit"),
    )
    assert client.calls == []
    assert lifecycle == []
    backend = DesktopBackend(
        root,
        REPOSITORY,
        providers=providers,
        runtime_settings=settings,
        provider_attestation=attestation,
    )
    assert backend.supports_source_answers
    assert ledger.snapshot("2026-11").liability_micro_rub == 0
    response = asyncio.run(providers.conversation.generate(provider_request()))
    assert response.text == "PUBLIC API reply"
    assert len(client.calls) == 1
    assert lifecycle == ["enter", "exit"]
    assert ledger.snapshot("2026-11").settled_reported_micro_rub > 0
    assert not attestation.supports(root / "foreign", settings, providers)
    assert not attestation.supports(root, settings, replace(providers))
    changed = settings.model_copy(update={"conversation_timeout_seconds": 99})
    assert not attestation.supports(root, changed, providers)
    with pytest.raises(DesktopBackendError, match="provider_attestation_binding_invalid"):
        DesktopBackend(
            root,
            REPOSITORY,
            providers=replace(providers),
            runtime_settings=settings,
            provider_attestation=attestation,
        )
    asyncio.run(backend.close())
    assert not backend.supports_source_answers
    # Headless hosts own these resources and dispose only after Core drain.
    ledger.close()
    assert not attestation.supports(root, settings, providers)


@pytest.mark.parametrize(
    "forged", [True, object(), OpenAIProviderAttestation.__new__(OpenAIProviderAttestation)]
)
def test_arbitrary_bundle_flags_and_duck_owners_cannot_enable_capability(
    tmp_path: Path, forged: object
) -> None:
    settings, providers, _ = build(tmp_path)
    assert not DesktopBackend(
        tmp_path, REPOSITORY, providers=providers, runtime_settings=settings
    ).supports_source_answers
    with pytest.raises(DesktopBackendError, match="provider_attestation_binding_invalid"):
        DesktopBackend(
            tmp_path,
            REPOSITORY,
            providers=providers,
            runtime_settings=settings,
            provider_attestation=cast(OpenAIProviderAttestation, forged),
        )


@pytest.mark.parametrize("stop", ["retired", "period", "prices", "ledger", "cap", "revoke"])
def test_capability_and_dispatch_stop_before_http_without_renewing_budget(
    tmp_path: Path, stop: str
) -> None:
    clock = [NOW]
    revoked = [False]

    def require_live() -> None:
        if revoked[0]:
            raise ValueError("fixture_revoked")

    settings = build_openai_settings(tmp_path, SecretStr("public-fixture-key"))
    ledger = UsageLedger(tmp_path / "usage", clock=lambda: clock[0])
    ledger.configure_period("2026-11", 1_000_000_000)
    client = PublicHTTP()
    expiry = NOW + timedelta(days=1 if stop == "prices" else 30)
    providers, attestation = build_budgeted_openai_providers(
        tmp_path,
        settings,
        client,
        ledger,
        PriceAssumptions(Decimal(100), NOW - timedelta(days=1), expiry),
        clock=lambda: clock[0],
        require_live=require_live,
    )
    assert attestation.supports(tmp_path, settings, providers)
    if stop == "retired":
        attestation.retire()
    elif stop == "period":
        clock[0] = datetime(2026, 12, 1, tzinfo=UTC)
    elif stop == "prices":
        clock[0] = expiry
    elif stop == "ledger":
        ledger.close()
    elif stop == "cap":
        ledger.reserve(
            AttemptSpec(
                attempt_id=uuid4(),
                provider=Provider.OPENAI,
                model=Model.GPT_6_LUNA,
                role=Role.CONVERSATION,
                reservation_micro_rub=1_000_000_000,
            )
        )
    else:
        revoked[0] = True
    assert not attestation.supports(tmp_path, settings, providers)
    with pytest.raises(ProviderUnavailable):
        asyncio.run(providers.conversation.generate(provider_request()))
    assert client.calls == []
    ledger.close()


def test_foreign_profile_cannot_be_attested(tmp_path: Path) -> None:
    settings = build_openai_settings(tmp_path, SecretStr("public-fixture-key"))
    ledger = UsageLedger(tmp_path / "usage", clock=lambda: NOW)
    try:
        with pytest.raises(OpenAIRuntimeConfigurationError):
            build_budgeted_openai_providers(
                tmp_path / "foreign",
                settings,
                PublicHTTP(),
                ledger,
                PriceAssumptions(Decimal(100), NOW, NOW + timedelta(days=1)),
            )
    finally:
        ledger.close()


def test_scope_seam_reads_canonical_session_without_selection_or_send(tmp_path: Path) -> None:
    root, providers, first, second = prepared(tmp_path)
    backend = DesktopBackend(root, REPOSITORY, providers=providers)
    backend.open()
    profile = uuid4()
    before = backend.history()
    scope = backend.assistant_read_scope(first, profile_id=profile, timezone="Europe/Moscow")
    assert scope.session_id == UUID(first)
    assert scope.profile_id == profile
    assert str(scope.identity_id) == backend.status()["identity_id"]
    assert backend.status()["session_id"] is None
    assert backend.history() == before
    assert backend.assistant_read_scope(
        second, profile_id=profile, timezone="Europe/Moscow"
    ).session_id == UUID(second)
    with pytest.raises(DesktopBackendError, match="session_missing"):
        backend.assistant_read_scope(str(uuid4()), profile_id=profile, timezone="UTC")
    asyncio.run(backend.close())
