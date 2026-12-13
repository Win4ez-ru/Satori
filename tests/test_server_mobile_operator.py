"""Operator enrollment and pinned TLS through the real Core, with a synthetic iCloud wire."""

import asyncio
import hashlib
import http.client
import io
import json
import logging
import ssl
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from satori.desktop.mobile_gateway.contracts import GatewayFault
from satori.server.__main__ import main
from satori.server.mobile_operator import MobileOperator
from satori.server.runtime import HeadlessRuntime
from tests.test_caldav_adapter import EVENT, Wire, discovery, report
from tests.test_server_runtime import REPOSITORY, prepared

AGENDA = "Что у меня в календаре завтра?"  # noqa: RUF001 - Russian user input.


def test_mobile_operator_pairs_and_reads_selected_dav_on_normal_wire(tmp_path: Path) -> None:
    root, providers, session, other = prepared(tmp_path)
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y%m%d")
    dav = Wire([*discovery(), report(EVENT.replace("20261104", tomorrow))])

    async def scenario() -> None:
        runtime = HeadlessRuntime(root, REPOSITORY, providers=providers, mobile_calendar_only=True)
        await runtime.start()
        namespace = root / "server-mobile"
        op = MobileOperator(
            runtime,
            namespace,
            timezone="UTC",
            port=0,
            private_bind=None,
            calendar_http=("synthetic", dav),
        )
        assert op.gateway.start()

        async def control(name: str, **values: object) -> dict[str, object]:
            return await op.execute(json.dumps({"operation": name, **values}))

        def request(
            method: str, path: str, data: dict[str, object] | None, token: str | None
        ) -> tuple[int, dict[str, Any]]:
            context = ssl.create_default_context(cafile=str(namespace / "server-cert.pem"))
            conn = http.client.HTTPSConnection(
                "127.0.0.1", op.gateway.port, context=context, timeout=15
            )
            try:
                conn.connect()
                assert conn.sock is not None
                cert = conn.sock.getpeercert(binary_form=True)
                assert cert is not None
                assert hashlib.sha256(cert).hexdigest() == op.gateway.endpoint()["sha256"]
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = "Bearer " + token
                conn.request(
                    method,
                    path,
                    body=json.dumps(data) if data is not None else None,
                    headers=headers,
                )
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        try:
            assert dav.calls == []
            pair = await control("pair-calendar")
            status, peer = await asyncio.to_thread(
                request,
                "POST",
                "/v1/pair",
                {"code": pair["code"], "deviceName": "Public test phone"},
                None,
            )
            assert status == 200
            token = peer["data"]["token"]
            device = await control("device")
            assert device["deviceID"] == peer["data"]["deviceID"]
            catalog = await control("calendar-catalog")
            select = {
                "device_id": device["deviceID"],
                "session_id": session,
                "indices": [1],
                "minutes": 5,
                "catalog_id": catalog["catalog_id"],
            }
            with pytest.raises(GatewayFault):
                await control("calendar-enable", **(select | {"device_id": str(uuid4())}))
            with pytest.raises(ValueError, match="invalid_selection"):
                await control("calendar-enable", **(select | {"indices": [2, 2]}))
            assert (await control("calendar-enable", **select))["count"] == 1
            status, summary = await asyncio.to_thread(request, "GET", "/v1/status", None, token)
            assert status == 200
            assert summary["data"]["sourceStatuses"][0]["connection"] == "connected"

            async def chat(sid: str, text: str) -> tuple[int, dict[str, Any]]:
                ident = str(uuid4())
                status, result = await asyncio.to_thread(
                    request,
                    "POST",
                    "/v1/chat",
                    {"requestID": ident, "sessionID": sid, "text": text},
                    token,
                )
                async with asyncio.timeout(25):
                    while status == 200 and result["data"]["state"] == "pending":
                        await asyncio.sleep(0.05)
                        status, result = await asyncio.to_thread(
                            request, "GET", "/v1/requests/" + ident, None, token
                        )
                return status, result

            status, result = await chat(session, AGENDA)
            assert status == 200
            assert result["data"]["card"]["source"] == "caldav"
            assert "PUBLIC SYNTHETIC" in result["data"]["card"]["body"]
            assert result["data"]["interactionID"] is None
            assert [call[0] for call in dav.calls] == ["PROPFIND"] * 3 + ["REPORT"]
            status, wrong_session = await chat(other, AGENDA)
            assert wrong_session["data"]["state"] == "unknown"
            assert wrong_session["data"]["card"] is None
            assert len(dav.calls) == 4
            await control("calendar-disable")
            status, result = await chat(session, AGENDA)
            assert status == 200
            assert result["data"]["card"]["type"] == "connection_required"
            _, result = await chat(session, "Привет!")
            assert result["data"]["interactionID"] is None
            assert len(dav.calls) == 4
            await control("revoke-device")
            status, _ = await asyncio.to_thread(request, "GET", "/v1/status", None, token)
            assert status in {401, 403}
        finally:
            await op.gateway.close()

    asyncio.run(scenario())


def test_calendar_only_cli_starts_inert_and_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
) -> None:
    root, _, _, _ = prepared(tmp_path)
    wire = Wire([])
    monkeypatch.setattr("satori.server.__main__.icloud_http", lambda: ("public", wire))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"operation":"endpoint"}\n'))
    # The command normally owns its process and silences logging for the private pipe.
    previous = logging.root.manager.disable
    request.addfinalizer(lambda: logging.disable(previous))
    assert (
        main(
            [
                "serve-mobile",
                "--calendar-only",
                "--icloud-read",
                "--port",
                "0",
                "--data-directory",
                str(root),
                "--repository-directory",
                str(REPOSITORY),
            ]
        )
        == 0
    )
    startup, endpoint, closed = map(json.loads, capsys.readouterr().out.splitlines())
    assert startup == endpoint
    assert startup["endpoint"].startswith("https://127.0.0.1:")
    assert len(startup["sha256"]) == 64
    assert closed["state"] == "closed"
    assert wire.calls == []


@pytest.mark.parametrize("address", ["0.0.0.0", "8.8.8.8", "::", "https://example.org"])
def test_private_bind_rejects_public_or_wildcard(tmp_path: Path, address: str) -> None:
    root, providers, _, _ = prepared(tmp_path)

    async def scenario() -> None:
        runtime = HeadlessRuntime(root, REPOSITORY, providers=providers)
        await runtime.start()
        try:
            with pytest.raises(GatewayFault):
                MobileOperator(
                    runtime,
                    root / "server-mobile",
                    timezone="UTC",
                    port=0,
                    private_bind=address,
                    calendar_http=None,
                )
            assert not (root / "server-mobile").exists()
        finally:
            await runtime.close()

    asyncio.run(scenario())
