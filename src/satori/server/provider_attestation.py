"""Factory-owned evidence of the existing all-role budgeted provider composition.

This is an in-process composition boundary, not a credential, source grant or a
cryptographic boundary against code already running as the application owner.
The unbudgeted adapter factory deliberately cannot issue this capability.
"""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from satori.config import Settings
from satori.desktop.backend import DesktopProviders
from satori.infrastructure.providers.openai_http import OpenAITransportError
from satori.infrastructure.providers.openai_structured import OpenAIStructuredTransport
from satori.server.budget import BudgetedOpenAITransport, PriceAssumptions
from satori.server.openai_runtime import (
    OPENAI_ROLES,
    OpenAIRuntimeConfigurationError,
    budget_model_for_role,
    build_openai_providers,
)
from satori.server.usage import UsageLedger

_FACTORY_SEAL = object()


def _noop() -> None:
    pass


class OpenAIProviderAttestation:
    """Exact provider/profile/budget binding, issued by the budgeted factory only."""

    def __init__(
        self,
        *,
        seal: object,
        directory: Path,
        settings: Settings,
        providers: DesktopProviders,
        ledger: UsageLedger,
        prices: PriceAssumptions,
        clock: Callable[[], datetime],
        require_live: Callable[[], None],
    ) -> None:
        if seal is not _FACTORY_SEAL:
            raise OpenAIRuntimeConfigurationError()
        self._seal = seal
        self._directory = directory
        explicit = {name: getattr(settings, name) for name in Settings.model_fields}
        self._settings = Settings(_env_file=None, **explicit)  # type: ignore[call-arg]
        self._providers = providers
        self._ledger, self._prices = ledger, prices
        self._clock, self._require_live = clock, require_live
        now = clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise OpenAIRuntimeConfigurationError()
        self._period = now.astimezone(UTC).strftime("%Y-%m")
        self._retired = False

    def bindings_valid(
        self, directory: Path, settings: Settings, providers: DesktopProviders | None
    ) -> bool:
        return (
            type(self) is OpenAIProviderAttestation
            and getattr(self, "_seal", None) is _FACTORY_SEAL
            and not self._retired
            and directory == self._directory
            and settings == self._settings
            and providers is self._providers
        )

    def require_live(self) -> None:
        """Recheck the existing ledger; never configure a cap, period or allowance."""
        try:
            self._require_live()
            now = self._clock()
            if (
                self._retired
                or now.tzinfo is None
                or now.utcoffset() is None
                or now.astimezone(UTC).strftime("%Y-%m") != self._period
                or not self._prices.reviewed_at <= now < self._prices.expires_at
            ):
                raise ValueError
            snapshot = self._ledger.snapshot(self._period)
            if snapshot.liability_micro_rub >= snapshot.cap_micro_rub:
                raise ValueError
        except Exception:
            raise OpenAITransportError("provider_attestation_unavailable") from None

    def supports(
        self, directory: Path, settings: Settings, providers: DesktopProviders | None
    ) -> bool:
        if not self.bindings_valid(directory, settings, providers):
            return False
        try:
            self.require_live()
        except OpenAITransportError:
            return False
        return True

    def retire(self) -> None:
        """End capability without disposing resources still owned by a draining host."""
        self._retired = True


class _FactoryRoleTransport:
    """Preserve owner drain around the complete reservation/accounting lifecycle."""

    def __init__(
        self,
        budgeted: BudgetedOpenAITransport,
        require_live: Callable[[], None],
        on_enter: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        self._budgeted, self._require_live = budgeted, require_live
        self._on_enter, self._on_exit = on_enter, on_exit

    def post_json(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> bytes:
        self._require_live()
        self._on_enter()
        try:
            return self._budgeted.post_json(
                path,
                payload,
                timeout_seconds=timeout_seconds,
                max_response_bytes=max_response_bytes,
            )
        finally:
            self._on_exit()


def build_budgeted_openai_providers(
    data_directory: Path,
    settings: Settings,
    client: OpenAIStructuredTransport,
    ledger: UsageLedger,
    prices: PriceAssumptions,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    require_live: Callable[[], None] = _noop,
    on_enter: Callable[[], None] = _noop,
    on_exit: Callable[[], None] = _noop,
) -> tuple[DesktopProviders, OpenAIProviderAttestation]:
    """Wire exact role transports to one supplied ledger without I/O or new budget.

    Caller owns credential/client/ledger custody. Unlike the general adapter
    factory, this factory creates every budget wrapper itself; arbitrary ports,
    status flags or duck-typed owners cannot attest a different provider bundle.
    """
    directory = data_directory.resolve()
    if (
        not data_directory.is_absolute()
        or ".." in data_directory.parts
        or settings.database_url != f"sqlite+pysqlite:///{directory / 'satori.db'}"
        or settings.source_policy_directory != directory / "source-policy"
        or settings.chat_log_path != str(directory / "satori-runtime.jsonl")
        or type(ledger) is not UsageLedger
        or type(prices) is not PriceAssumptions
    ):
        raise OpenAIRuntimeConfigurationError()

    def require_attested_live() -> None:
        attestation.require_live()

    transports = {
        role: _FactoryRoleTransport(
            BudgetedOpenAITransport(
                client,
                ledger,
                role,
                prices,
                clock=clock,
                model=budget_model_for_role(settings, role),
            ),
            require_attested_live,
            on_enter,
            on_exit,
        )
        for role in OPENAI_ROLES
    }
    providers = build_openai_providers(settings, transports)
    attestation = OpenAIProviderAttestation(
        seal=_FACTORY_SEAL,
        directory=directory,
        settings=settings,
        providers=providers,
        ledger=ledger,
        prices=prices,
        clock=clock,
        require_live=require_live,
    )
    return providers, attestation
