"""The sample feed must yield the same evidence the paired iPhone server requires."""

import asyncio

import pytest
from simulator_demo import sources


@pytest.mark.parametrize(
    ("peer", "topic", "known", "minutes"),
    [("Андрей", "покер", True, 120), ("Мария", "обед", False, None), ("Миша", "теннис", True, 120)],
)
def test_simulator_conversation_is_grounded_in_its_selected_peer(
    tmp_path, peer, topic, known, minutes
):
    _, selection = sources(tmp_path, False, duration_known=known, peer=peer, topic=topic)
    read, guard = selection()
    check = asyncio.run(read(guard))
    assert check.peer_label == peer
    assert check.change.status == "confirmed"
    assert check.change.topic == topic
    assert check.change.duration_minutes == minutes


@pytest.mark.parametrize(
    ("scenario", "adjacent"),
    [
        ("free", False),
        ("conflict", False),
        ("duration", False),
        ("unavailable", False),
        ("conflict", True),
    ],
)
def test_live_preview_runs_normal_chat_and_calendar(tmp_path, monkeypatch, scenario, adjacent):
    """Use the peer passed to simctl. Only the launch of the GUI is replaced."""
    import hashlib
    import http.client
    import json
    import ssl
    from contextlib import suppress
    from datetime import time
    from types import SimpleNamespace
    from uuid import uuid4

    from simulator_demo import DemoTiming, prepared, serve

    profile = prepared(tmp_path)
    options = SimpleNamespace(
        scenario=scenario,
        device="test-simulator",
        bundle_id="local.satori.schedule",
        peer="Мария",
        topic="обед",
    )

    async def run():
        launched = asyncio.get_running_loop().create_future()

        async def fake_launch(*args, env):
            assert args[:3] == ("xcrun", "simctl", "launch")
            assert options.bundle_id in args
            assert "--meeting-demo" in args
            launched.set_result(
                (
                    json.loads(env["SIMCTL_CHILD_SATORI_FIXTURE_PEER"]),
                    env["SIMCTL_CHILD_SATORI_FIXTURE_SESSION"],
                )
            )
            return SimpleNamespace(wait=lambda: asyncio.sleep(0, result=0))

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_launch)
        timing = (
            DemoTiming(
                start=time(12), end=time(12, 45), busy_start=time(12, 45), busy_end=time(13, 30)
            )
            if adjacent
            else DemoTiming()
        )
        service = asyncio.create_task(serve(profile, tmp_path, options, timing=timing))
        try:
            done, _ = await asyncio.wait(
                [launched, service], timeout=25, return_when=asyncio.FIRST_COMPLETED
            )
            if service in done:
                await service
            assert launched.done(), "Sample server did not finish pairing"
            peer, session = launched.result()

            def wire(method, path, payload=None):
                endpoint = peer["endpoint"]
                port = int(endpoint["url"].rsplit(":", 1)[1])
                context = ssl.create_default_context(
                    cafile=str(profile[0] / "server-mobile/server-cert.pem")
                )
                conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=10)
                try:
                    conn.connect()
                    assert (
                        hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
                        == endpoint["fingerprint"]
                    )
                    conn.request(
                        method,
                        path,
                        json.dumps(payload) if payload else None,
                        {
                            "Authorization": "Bearer " + peer["token"],
                            "Content-Type": "application/json",
                        },
                    )
                    reply = conn.getresponse()
                    assert reply.status in {200, 202}
                    return json.load(reply)["data"]
                finally:
                    conn.close()

            async def chat(text):
                ident = str(uuid4())
                reply = await asyncio.to_thread(
                    wire,
                    "POST",
                    "/v1/chat",
                    {"requestID": ident, "sessionID": session, "text": text},
                )
                for _ in range(100):
                    if reply["state"] != "pending":
                        break
                    await asyncio.sleep(0.05)
                    reply = await asyncio.to_thread(wire, "GET", "/v1/requests/" + ident)
                assert reply["state"] == "completed"
                return reply

            answer = await chat("Привет, Сатори!")
            assert answer["kind"] == "conversation"
            assert answer["text"]
            result = (await chat("Проверь встречу из Telegram"))["card"]
            if scenario == "unavailable":
                meeting = result.get("meeting")
                if meeting:
                    assert not meeting["canAdd"]
                    assert meeting["availability"] == "unavailable"
                else:
                    assert result["status"] in {"permission_required", "partial"}
                return
            meeting = result["meeting"]
            assert meeting["title"] == "Обед"
            assert meeting["peer"] == "Мария"
            if scenario == "duration":
                assert meeting["availability"] == "duration_needed"
                assert not meeting["canAdd"]
                meeting = (await chat("два часа"))["card"]["meeting"]
            available = scenario != "conflict" or adjacent
            assert meeting["canAdd"] is available
            receipt = (await chat("добавь"))["card"]
            assert receipt.get("calendarWriteConfirmed") is available
        finally:
            service.cancel()
            with suppress(asyncio.CancelledError):
                await service

    asyncio.run(run())
