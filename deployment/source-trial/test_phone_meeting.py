# ruff: noqa: RUF001 - real Russian chat input.
"""Exercise the normal pinned mobile chat endpoint with a TDLib history and CalDAV fixture."""

import asyncio
import hashlib
import http.client
import json
import ssl
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from accounts import SourceError, Vault
from phone import Phone
from telegram_source import Telegram
from test_sources import TDFixture, message
from tests.test_caldav_adapter import EVENT, WORK, Wire, discovery, props, report, xml
from tests.test_caldav_adapter import dav as resource
from tests.test_server_runtime import REPOSITORY, prepared

from satori.desktop.mobile_gateway.contracts import GatewayFault
from satori.infrastructure.assistant.caldav_transport import CalDAVResponse
from satori.server.mobile_operator import MobileOperator
from satori.server.runtime import HeadlessRuntime


class TestCalendar(Wire):
    __test__ = False

    def __init__(self):
        super().__init__(discovery())
        self.event = None
        self.created = {}

    def request(self, method, url, *, headers, body, before_dispatch):
        if self.responses:
            return super().request(
                method, url, headers=headers, body=body, before_dispatch=before_dispatch
            )
        before_dispatch()
        self.calls.append((method, url, dict(headers), body))
        if method == "REPORT":
            return report(self.event) if self.event else xml()
        if method == "PROPFIND" and url == WORK:
            return xml(resource(WORK, props()))
        if method == "GET":
            return (
                CalDAVResponse(200, {}, self.created[url])
                if url in self.created
                else CalDAVResponse(404)
            )
        if method == "PUT":
            assert url.startswith(WORK)
            assert headers["If-None-Match"] == "*"
            if url in self.created:
                return CalDAVResponse(412)
            self.created[url] = body
            return CalDAVResponse(201)
        raise AssertionError((method, url))


@pytest.mark.parametrize(
    ("operation", "fault", "expected"),
    [
        ("device", "device_revoked", "phone_pairing_required"),
        ("device", "device_expired", "phone_pairing_required"),
        ("device", "core_unavailable", "phone_core_unavailable"),
        ("sessions", "device_revoked", "phone_device_revoked"),
    ],
)
def test_phone_reports_when_a_new_pairing_code_is_needed(operation, fault, expected):
    async def execute(line):
        assert json.loads(line) == {"operation": operation}
        raise GatewayFault(fault)

    phone = SimpleNamespace(
        resume=lambda: None, operator=SimpleNamespace(execute=execute), wait=asyncio.run
    )
    with pytest.raises(SourceError) as caught:
        Phone.command(phone, {"operation": operation})
    assert caught.value.args == (expected,)


@pytest.mark.parametrize(("conflict", "write"), [(True, True), (False, True), (False, False)])
def test_meeting_via_normal_chat(tmp_path, conflict, write):
    root, providers, sid, other = prepared(tmp_path)
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    friday = today + timedelta(days=(4 - today.weekday()) % 7 or 1)
    when = "завтра" if today.weekday() == 4 else "в пятницу"
    stamp = int(datetime.now(UTC).timestamp()) - 2
    sample = [
        {
            **message(2, 456, "Договорились", stamp + 1),
            "reply_to": {"@type": "messageReplyToMessage", "chat_id": 123, "message_id": 1},
        },
        message(1, 123, f"Давай на покер {when} в 19:00?", stamp),
    ]

    class TelegramWire(TDFixture):
        def rpc(self, method, **fields):
            if method == "getChatHistory":
                self.calls.append(method)
                return {
                    "@type": "messages",
                    "messages": [
                        row
                        for row in sample
                        if not fields["from_message_id"] or row["id"] <= fields["from_message_id"]
                    ][: fields["limit"]],
                }
            return super().rpc(method, **fields)

    td = TelegramWire()
    vault = Vault(tmp_path, b"Q" * 32)
    tg = Telegram(vault, lambda: td)
    tg.enroll(123, "a" * 32)
    td.authorized = True
    tg.select("@fixture")
    phone = SimpleNamespace(telegram=tg, vault=vault, lock=threading.Lock())
    event = (
        EVENT.replace("20261104", friday.strftime("%Y%m%d"))
        .replace("090000Z", "154500Z")
        .replace("100000Z", "163000Z")
    )
    # Change the calendar between turns to prove the follow-up reads the source again.
    dav = TestCalendar()
    dav.event = event if conflict else None

    async def run():
        runtime = HeadlessRuntime(root, REPOSITORY, providers=providers, mobile_calendar_only=True)
        await runtime.start()
        ns = root / "server-mobile"
        op = MobileOperator(
            runtime,
            ns,
            timezone="Europe/Moscow",
            port=0,
            private_bind=None,
            calendar_http=("synthetic", dav),
            meeting_selection=lambda: Phone.selection(phone),
        )
        assert op.gateway.start()

        async def ctl(operation, **kw):
            return await op.execute(json.dumps({"operation": operation, **kw}))

        def wire(method, path, body=None, token=None):
            client = http.client.HTTPSConnection(
                "127.0.0.1",
                op.gateway.port,
                context=ssl.create_default_context(cafile=str(ns / "server-cert.pem")),
                timeout=10,
            )
            try:
                client.connect()
                assert (
                    hashlib.sha256(client.sock.getpeercert(True)).hexdigest()
                    == op.gateway.endpoint()["sha256"]
                )
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = "Bearer " + token
                client.request(method, path, json.dumps(body) if body else None, headers)
                result = client.getresponse()
                return result.status, json.loads(result.read())
            finally:
                client.close()

        try:
            pair = await ctl("pair-meeting")
            status, response = await asyncio.to_thread(
                wire, "POST", "/v1/pair", {"code": pair["code"], "deviceName": "Fixture iPhone"}
            )
            assert status == 200
            token = response["data"]["token"]
            assert "source.telegram" in response["data"]["capabilities"]

            async def chat(session, text="Проверь встречу из Telegram"):
                ident = str(uuid4())
                status, data = await asyncio.to_thread(
                    wire,
                    "POST",
                    "/v1/chat",
                    {
                        "requestID": ident,
                        "sessionID": session,
                        "text": text,
                    },
                    token,
                )
                for _ in range(70):
                    if status == 200 and data.get("data", {}).get("state") == "completed":
                        return data["data"]["card"]
                    await asyncio.sleep(0.03)
                    status, data = await asyncio.to_thread(
                        wire, "GET", "/v1/requests/" + ident, None, token
                    )
                return None

            assert (await chat(sid))["type"] == "connection_required"
            assert "getChatHistory" not in td.calls
            catalog = await ctl("calendar-catalog")
            opts = {
                "session_id": sid,
                "device_id": response["data"]["deviceID"],
                "indices": [1],
                "catalog_id": catalog["catalog_id"],
                "minutes": 5,
                "with_meeting": True,
            }
            if write:
                opts.update(allow_meeting_create=True, create_target_index=1)
            await ctl("calendar-enable", **opts)
            followup = "А в это время я свободен?"
            first_followup = await chat(sid, followup)
            assert first_followup is not None
            assert first_followup["type"] == "clarification"
            assert "getChatHistory" not in td.calls
            card = await chat(sid)
            assert card is not None
            assert card["title"] == "Встреча из Telegram"
            assert "19:00" in card["body"]
            assert ("PUBLIC SYNTHETIC" in card["body"]) is conflict
            if write and not conflict:
                assert "добав" in card["body"].casefold()
            assert "Давай на покер" not in json.dumps(card, ensure_ascii=False)
            reads = td.calls.count("getChatHistory")
            dav.event = None if conflict else event
            followup_card = await chat(sid, followup)
            assert followup_card is not None
            assert "19:00" in followup_card["body"]
            assert ("PUBLIC SYNTHETIC" in followup_card["body"]) is not conflict
            assert td.calls.count("getChatHistory") > reads
            reads = td.calls.count("getChatHistory")
            await chat(other, followup)
            assert td.calls.count("getChatHistory") == reads
            # The start itself is free in both cases. In the busy case another appointment
            # begins 45 minutes into the two-hour meeting, after the earlier card was shown.
            dav.event = (
                event.replace("154500Z", "164500Z").replace("163000Z", "173000Z")
                if conflict
                else None
            )
            if write:
                prompt = await chat(sid, "Добавь")
                assert prompt is not None
                assert not dav.created
                assert any(
                    word in prompt["body"].casefold()
                    for word in ("длительн", "сколько", "до какого")
                )
                result = await chat(sid, "Два часа")
                assert result is not None
                if conflict:
                    assert "PUBLIC SYNTHETIC" in result["body"]
                    assert not dav.created
                else:
                    assert len(dav.created) == 1
                    item = next(iter(dav.created.values()))
                    assert friday.strftime("%Y%m%dT160000Z").encode() in item
                    assert friday.strftime("%Y%m%dT180000Z").encode() in item
                    assert "покер" in item.decode().casefold()
                    await chat(sid, "Добавь на два часа")
                    assert sum(m == "PUT" for m, *_ in dav.calls) == 1
            else:
                await chat(sid, "Добавь на два часа")
                assert not dav.created
            reads = td.calls.count("getChatHistory")
            await ctl("calendar-disable")
            assert (await chat(sid))["type"] == "connection_required"
            assert td.calls.count("getChatHistory") == reads
            assert (await chat(sid, followup))["type"] == "clarification"
            assert td.calls.count("getChatHistory") == reads
        finally:
            await op.gateway.close()

    asyncio.run(run())
