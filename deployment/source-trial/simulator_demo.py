"""Disposable loopback Satori with a fictional Telegram chat and CalDAV collection."""

# ruff: noqa: RUF001 - literal Russian invitations and operator messages.

import argparse
import asyncio
import http.client
import json
import os
import ssl
import tempfile
import threading
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from accounts import Vault
from phone import Phone
from telegram_source import Telegram
from test_phone_meeting import TestCalendar
from test_sources import TDFixture, message
from tests.test_caldav_adapter import EVENT, report
from tests.test_server_runtime import REPOSITORY, prepared, success_response

from satori.server.mobile_operator import MobileOperator
from satori.server.runtime import HeadlessCommand, HeadlessRuntime


@dataclass(frozen=True)
class DemoTiming:
    day: date | None = None
    start: time = time(19)
    end: time = time(21)
    busy_start: time = time(19, 45)
    busy_end: time = time(20, 30)


DEFAULT_TIMING = DemoTiming()


def clock(value: str) -> time:
    try:
        parsed = datetime.strptime(value, "%H:%M").time()
    except ValueError as error:
        raise argparse.ArgumentTypeError("Введи время в формате ЧЧ:ММ.") from error
    return parsed


class SampleDialogue(TDFixture):
    def __init__(self, day, *, peer="Андрей", topic="покер", start="19:00", end="21:00"):
        super().__init__()
        self.peer = peer
        interval = f"с {start} до {end}" if end else f"в {start}"
        now = int(datetime.now(UTC).timestamp())
        self.rows = [
            {
                **message(2, 456, "Договорились!", now - 1),
                "reply_to": {"@type": "messageReplyToMessage", "chat_id": 123, "message_id": 1},
            },
            message(1, 123, f"Давай на {topic} {day:%Y-%m-%d} {interval}?", now - 2),
        ]

    def rpc(self, method, **fields):
        if method == "getChatHistory":
            cursor = fields["from_message_id"]
            rows = [row for row in self.rows if not cursor or row["id"] <= cursor]
            return {"@type": "messages", "messages": rows[: fields["limit"]]}
        if method in {"getChat", "searchPublicChat"}:
            return {**super().rpc(method, **fields), "title": self.peer}
        return super().rpc(method, **fields)


class DemoCalendar(TestCalendar):
    unavailable = False

    def request(self, method, url, *, headers, body, before_dispatch):
        if method == "REPORT" and self.unavailable:
            before_dispatch()
            return report(status=403)
        if method == "REPORT" and self.created:
            before_dispatch()
            return report(next(iter(self.created.values())).decode())
        return super().request(
            method, url, headers=headers, body=body, before_dispatch=before_dispatch
        )


def sources(
    path,
    conflict,
    *,
    duration_known=True,
    unavailable=False,
    peer="Андрей",
    topic="покер",
    timing=DEFAULT_TIMING,
):
    zone = ZoneInfo("Europe/Moscow")
    today = datetime.now(zone).date()
    day = timing.day or today + timedelta(days=(4 - today.weekday()) % 7 or 7)
    td = SampleDialogue(
        day,
        peer=peer,
        topic=topic,
        start=timing.start.strftime("%H:%M"),
        end=timing.end.strftime("%H:%M") if duration_known else None,
    )
    vault = Vault(path, os.urandom(32))
    telegram = Telegram(vault, lambda: td)
    telegram.enroll(123, "a" * 32)
    td.authorized = True
    telegram.select(123)
    phone = SimpleNamespace(telegram=telegram, vault=vault, lock=threading.Lock())
    calendar = DemoCalendar()
    calendar.unavailable = unavailable
    if conflict:
        start = datetime.combine(day, timing.busy_start, tzinfo=zone)
        end = datetime.combine(day, timing.busy_end, tzinfo=zone)
        if end <= start:
            end += timedelta(days=1)
        calendar.event = (
            EVENT.replace("20261104T090000Z", start.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"))
            .replace("20261104T100000Z", end.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"))
            .replace("PUBLIC SYNTHETIC", "Созвон с командой")
        )
    return calendar, lambda: Phone.selection(phone)


async def serve(profile, path, args, *, timing=DEFAULT_TIMING):
    root, providers, _, session = profile
    providers.conversation.response = success_response(
        "Я проверю договорённость в выбранном диалоге и твоём календаре."
    )
    runtime = HeadlessRuntime(root, REPOSITORY, providers=providers)
    await runtime.start()
    await runtime.execute(
        HeadlessCommand(
            operation="send",
            session_id=session,
            request_id=str(uuid4()),
            text="О какой встрече мы договорились?",
        )
    )
    providers.conversation.response = success_response(
        "Сообщение дошло до тестовой Сатори. В этом режиме отвечает вымышленный собеседник."
    )
    calendar, selection = sources(
        path,
        args.scenario == "conflict",
        duration_known=args.scenario != "duration",
        unavailable=args.scenario == "unavailable",
        peer=args.peer,
        topic=args.topic,
        timing=timing,
    )
    ns = root / "server-mobile"
    op = MobileOperator(
        runtime,
        ns,
        timezone="Europe/Moscow",
        port=0,
        private_bind=None,
        calendar_http=("synthetic", calendar),
        meeting_selection=selection,
    )
    try:
        if not op.gateway.start():
            raise RuntimeError("Не удалось открыть тестовый сервер на loopback.")
        pair = await op.execute(json.dumps({"operation": "pair-meeting"}))

        def pair_phone():
            with_cert = ssl.create_default_context(cafile=str(ns / "server-cert.pem"))
            client = http.client.HTTPSConnection("127.0.0.1", op.gateway.port, context=with_cert)
            try:
                client.request(
                    "POST",
                    "/v1/pair",
                    json.dumps({"code": pair["code"], "deviceName": "Simulator"}),
                    {"Content-Type": "application/json"},
                )
                return json.load(client.getresponse())["data"]
            finally:
                client.close()

        peer = await asyncio.to_thread(pair_phone)
        catalog = await op.execute('{"operation":"calendar-catalog"}')
        await op.execute(
            json.dumps(
                dict(
                    operation="calendar-enable",
                    session_id=session,
                    device_id=peer["deviceID"],
                    indices=[1],
                    catalog_id=catalog["catalog_id"],
                    minutes=60,
                    with_meeting=True,
                    allow_meeting_create=True,
                    create_target_index=1,
                )
            )
        )
        peer["endpoint"] = {
            "url": f"https://127.0.0.1:{op.gateway.port}",
            "fingerprint": pair["sha256"],
        }
        env = {
            **os.environ,
            "SIMCTL_CHILD_SATORI_FIXTURE_PEER": json.dumps(peer),
            "SIMCTL_CHILD_SATORI_FIXTURE_SESSION": session,
        }
        child = await asyncio.create_subprocess_exec(
            "xcrun",
            "simctl",
            "launch",
            "--terminate-running-process",
            args.device,
            args.bundle_id,
            "--meeting-demo",
            "-AppleLanguages",
            "(ru)",
            "-AppleLocale",
            "ru_RU",
            "-AppleInterfaceStyle",
            "Dark",
            env=env,
        )
        if await child.wait():
            raise RuntimeError("Не удалось запустить приложение в Simulator.")
        print(
            "Тестовая Сатори запущена. Оставь это окно открытым. Для завершения нажми Ctrl+C.",
            flush=True,
        )
        await asyncio.Event().wait()
    finally:
        await op.gateway.close()
        await runtime.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=["free", "conflict", "duration", "unavailable"])
    parser.add_argument("device")
    parser.add_argument("--peer", default="Андрей")
    parser.add_argument("--topic", default="покер")
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--start", type=clock, default=time(19))
    parser.add_argument("--end", type=clock, default=time(21))
    parser.add_argument("--busy-start", type=clock, default=time(19, 45))
    parser.add_argument("--busy-end", type=clock, default=time(20, 30))
    parser.add_argument("--bundle-id", default="local.satori.meetingpreview")
    options = parser.parse_args()
    timing = DemoTiming(
        options.date, options.start, options.end, options.busy_start, options.busy_end
    )
    with tempfile.TemporaryDirectory(prefix="satori-sim-") as tmp:
        path = Path(tmp)
        with suppress(KeyboardInterrupt):
            asyncio.run(serve(prepared(path), path, options, timing=timing))
