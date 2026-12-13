"""Private headless operator worker. No public listener or automatic migration."""

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TextIO

from pydantic import SecretStr, ValidationError

from satori.config import OpenAIModelProfile
from satori.infrastructure.providers.openai_http import OpenAIHttpClient
from satori.server.budget import PriceAssumptions
from satori.server.mobile_operator import MobileOperator, icloud_http
from satori.server.openai_runtime import build_openai_settings
from satori.server.provider_attestation import (
    OpenAIProviderAttestation,
    build_budgeted_openai_providers,
)
from satori.server.runtime import HeadlessCommand, HeadlessError, HeadlessRuntime
from satori.server.usage import UsageLedger

MAX_RECORD_CHARS = 64_000


def _money(value: str) -> Decimal:
    try:
        result = Decimal(value)
        if not result.is_finite() or not 0 < result <= 3000 or result * 1_000_000 % 1:
            raise ValueError
        return result
    except (InvalidOperation, ValueError):
        raise argparse.ArgumentTypeError("expected_positive_rub_at_most_3000") from None


def _utc_date(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError
        return parsed.astimezone(UTC)
    except ValueError:
        raise argparse.ArgumentTypeError("expected_aware_utc_datetime") from None


async def serve_private_stream(
    runtime: HeadlessRuntime, source: TextIO, destination: TextIO
) -> None:
    """Trusted local pipe; its responses are IPC, never diagnostic logs.

    A remote client must use the separately authenticated gateway, not expose
    this stream through a public command/file endpoint. EOF drains existing work.
    """
    while True:
        line = await asyncio.to_thread(source.readline, MAX_RECORD_CHARS + 1)
        if not line:
            break
        try:
            if len(line) > MAX_RECORD_CHARS or not line.endswith("\n"):
                while line and not line.endswith("\n"):
                    line = await asyncio.to_thread(source.readline, MAX_RECORD_CHARS + 1)
                raise ValueError
            command = HeadlessCommand.model_validate_json(line)
            value = await runtime.execute(command)
            result = {"event": "result", "data": value}
        except HeadlessError as error:
            result = {"event": "error", "code": error.code}
        except (ValidationError, ValueError):
            result = {"event": "error", "code": "command_rejected"}
        except Exception:
            result = {"event": "error", "code": "operation_failed"}
        destination.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n")
        destination.flush()


async def _run(arguments: argparse.Namespace) -> dict[str, object]:
    client: OpenAIHttpClient | None = None
    ledger: UsageLedger | None = None
    attestation: OpenAIProviderAttestation | None = None
    mobile = arguments.operation == "serve-mobile"
    if not mobile and (arguments.icloud_read or arguments.private_bind or arguments.calendar_only):
        raise ValueError("mobile_options_require_serve_mobile")
    if arguments.calendar_only and (arguments.openai or not arguments.icloud_read):
        raise ValueError("calendar_only_requires_icloud_without_model")
    calendar = icloud_http() if arguments.icloud_read else None
    if arguments.openai:
        key = os.environ.get("SATORI_OPENAI_API_KEY", "")
        if (
            not key
            or not arguments.usage_directory
            or arguments.rub_per_usd_ceiling is None
            or arguments.tariff_reviewed_utc is None
            or arguments.tariff_expires_utc is None
        ):
            raise ValueError("openai_configuration_required")
        # Explicit caller values only. No project .env or arbitrary provider keys
        # are discovered by this command; secret values are never CLI arguments.
        settings = build_openai_settings(
            arguments.data_directory,
            SecretStr(key),
            model_profile=OpenAIModelProfile(arguments.model_profile),
        )
        now = datetime.now(UTC)
        prices = PriceAssumptions(
            arguments.rub_per_usd_ceiling,
            arguments.tariff_reviewed_utc,
            arguments.tariff_expires_utc,
        )
        if not prices.reviewed_at <= now < prices.expires_at:
            raise ValueError("price_review_expired")
        ledger = UsageLedger(arguments.usage_directory)
        try:
            ledger.configure_period(
                now.strftime("%Y-%m"), int(arguments.model_budget_rub * 1_000_000)
            )
            client = OpenAIHttpClient(settings.openai_base_url, key)
            providers, attestation = build_budgeted_openai_providers(
                arguments.data_directory, settings, client, ledger, prices
            )
            runtime = HeadlessRuntime(
                arguments.data_directory,
                arguments.repository_directory,
                providers=providers,
                runtime_settings=settings,
                provider_attestation=attestation,
            )
        except Exception:
            if client is not None:
                client.close()
            ledger.close()
            raise
    else:
        if (
            arguments.operation != "check" and not (mobile and arguments.calendar_only)
        ) or arguments.model_profile != OpenAIModelProfile.ALL_LUNA.value:
            raise ValueError("explicit_openai_mode_required")
        runtime = HeadlessRuntime(
            arguments.data_directory,
            arguments.repository_directory,
            mobile_calendar_only=arguments.calendar_only,
        )
    try:
        await runtime.start()
        try:
            if mobile:
                operator = MobileOperator(
                    runtime,
                    arguments.data_directory / "server-mobile",
                    timezone=arguments.timezone,
                    port=arguments.port,
                    private_bind=arguments.private_bind,
                    calendar_http=calendar,
                )
                await operator.serve(sys.stdin, sys.stdout)
            elif arguments.operation == "serve-stdio":
                await serve_private_stream(runtime, sys.stdin, sys.stdout)
        finally:
            result = await runtime.close()
    finally:
        # The runtime close contract drains before transport/store disposal.
        # A failed drain is unknown; this CLI exits rather than starting a second owner.
        if client is not None:
            client.close()
        if ledger is not None:
            if attestation is not None:
                attestation.retire()
            ledger.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Satori private headless operator worker")
    parser.add_argument("operation", choices=["check", "serve-stdio", "serve-mobile"])
    parser.add_argument("--data-directory", type=Path, required=True)
    parser.add_argument("--repository-directory", type=Path, required=True)
    parser.add_argument("--openai", action="store_true")
    parser.add_argument(
        "--model-profile",
        choices=[profile.value for profile in OpenAIModelProfile],
        default=OpenAIModelProfile.ALL_LUNA.value,
    )
    parser.add_argument("--usage-directory", type=Path)
    parser.add_argument("--model-budget-rub", type=_money, default=Decimal("500"))
    parser.add_argument("--rub-per-usd-ceiling", type=_money)
    parser.add_argument("--tariff-reviewed-utc", type=_utc_date)
    parser.add_argument("--tariff-expires-utc", type=_utc_date)
    parser.add_argument("--private-bind", help="Exact private VPN/LAN IP; default is loopback")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--timezone", default="Europe/Moscow")
    parser.add_argument(
        "--icloud-read",
        action="store_true",
        help="Allow explicit calendar discovery and read grants",
    )
    parser.add_argument(
        "--calendar-only",
        action="store_true",
        help="Serve deterministic calendar reads without a model",
    )
    arguments = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(_run(arguments))
    except HeadlessError as error:
        print(json.dumps({"state": "rejected", "reason": error.code}))
        return 1
    except Exception:
        print(json.dumps({"state": "rejected", "reason": "configuration_or_runtime_rejected"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
