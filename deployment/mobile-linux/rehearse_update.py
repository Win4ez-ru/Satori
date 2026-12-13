"""Rehearse on a generated private profile; never accepts a user's profile path."""

import argparse
import asyncio
import contextlib
import hashlib
import http.client
import importlib.util
import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from update import BASE, CANDIDATE, LAUNCHER, Releases, Service, read_bundle, require, runtime_files

QUESTION = "Я сегодня впервые запустил свой проект и очень рад."
ANSWER = "Запомнила наш первый запуск."


async def seed(profile, repository):
    sys.path.insert(0, str(repository / "src"))
    from satori.core.conversation import ConversationProviderResponse
    from satori.core.episode import (
        EpisodeEvidenceProposal,
        EpisodeFormationProposal,
        EpisodeFormationProviderResponse,
    )
    from satori.desktop.backend import DesktopBackend, DesktopProviders

    class Reply:
        async def generate(self, request):
            return ConversationProviderResponse(ANSWER, "fixture", "fixture", "stop")

    class Episode:
        async def generate_structured(self, request):
            user = next(m for m in request.messages if m.role.value == "user")
            evidence = EpisodeEvidenceProposal(message_id=user.message_id, quote=QUESTION)
            proposal = EpisodeFormationProposal(1, True, QUESTION, 0.82, 0.95, (evidence,))
            return EpisodeFormationProviderResponse(proposal, "fixture", "fixture", "fixture.v1")

    profile.mkdir(mode=0o700)
    owner = DesktopBackend(profile, repository, providers=DesktopProviders(Reply(), Episode()))
    try:
        owner.open()
        owner.activate()
        session = str(owner.new_session()["session_id"])
        reply = await owner.send_for_session(QUESTION, "upgrade-fixture", session)
        require(reply["text"] == ANSWER, "history fixture failed")
        return session
    finally:
        await owner.close()


def memory(profile):
    db = profile / "satori.db"
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        result = []
        for table in ("episodic_memories", "memory_evidence"):
            rows = conn.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()
            require(len(rows) > 0, "empty memory fixture: " + table)
            result.append(rows)
        return result


async def relay(channel, accept, stop):
    # The macOS sandbox supports Unix socketpairs but forbids binding Unix pathnames.
    # Each request gets a fresh, private inherited stream; HTTPS stays on real TCP.
    loop = asyncio.get_running_loop()
    tasks = set()

    async def attach(peer):
        reader, writer = await asyncio.open_connection(sock=peer)
        accept(reader, writer)

    def receive():
        data, handles, _, _ = socket.recv_fds(channel, 1, 1)
        if not data:
            stop.set()
            return
        require(len(handles) == 1, "invalid fixture control channel")
        peer = socket.socket(fileno=handles[0])
        peer.setblocking(False)
        task = loop.create_task(attach(peer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    loop.add_reader(channel, receive)
    try:
        await stop.wait()
    finally:
        loop.remove_reader(channel)
        if tasks:
            await asyncio.gather(*tasks)


def child():
    path, descriptor, *arguments = sys.argv[2:]
    spec = importlib.util.spec_from_file_location("fixture_launcher", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with socket.socket(fileno=int(descriptor)) as channel:

        async def inherited(path, accept, stop):
            await relay(channel, accept, stop)

        module.wait_control = inherited
        sys.argv = [path, *arguments]
        return module.main()


class TrialService(Service):
    def __init__(self, root, profile, runner, socketpair):
        super().__init__(root / "operator.sock")
        self.root, self.profile, self.runner = root, profile, runner
        self.socketpair = socketpair
        self.proc = self.channel = None
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(root), "LANG": "C.UTF-8"}
        self.env["CREDENTIALS_DIRECTORY"] = str(root / "credentials")

    def stop(self):
        if self.proc:
            if self.proc.poll() is None:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
                raise
            finally:
                self.proc = None
                if self.channel:
                    self.channel.close()
                    self.channel = None

    def restart(self):
        self.stop()
        command = [sys.executable, "-I", "-B"]
        args = [
            "--profile",
            str(self.profile),
            "--control",
            str(self.control),
            "serve",
            "--port",
            str(self.port),
        ]
        if self.socketpair:
            self.channel, peer = socket.socketpair()
            with peer:
                command += [
                    str(Path(__file__).resolve()),
                    "child",
                    str(self.runner),
                    str(peer.fileno()),
                    *args,
                ]
                self.proc = subprocess.Popen(
                    command, env=self.env, pass_fds=(peer.fileno(),), stdout=subprocess.DEVNULL
                )
        else:
            self.proc = subprocess.Popen(
                [*command, str(self.runner), *args], env=self.env, stdout=subprocess.DEVNULL
            )

    def command(self, operation):
        require(self.proc is not None and self.proc.poll() is None, "service stopped")
        if not self.socketpair:
            return super().command(operation)
        with contextlib.ExitStack() as stack:
            client, peer = socket.socketpair()
            stack.enter_context(client)
            stack.enter_context(peer)
            client.settimeout(10)
            socket.send_fds(self.channel, [b"r"], [peer.fileno()])
            client.sendall((json.dumps({"operation": operation}) + "\n").encode())
            with client.makefile("rb") as reader:
                return json.loads(reader.readline(100000))


def request(endpoint, profile, method, path, token=None, data=None):
    url = urlsplit(endpoint["endpoint"])
    cert = profile / "server-mobile" / "server-cert.pem"
    conn = http.client.HTTPSConnection(
        url.hostname, url.port, context=ssl.create_default_context(cafile=str(cert)), timeout=8
    )
    try:
        conn.connect()
        require(
            hashlib.sha256(conn.sock.getpeercert(True)).hexdigest() == endpoint["sha256"],
            "client TLS pin changed",
        )
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        conn.request(method, path, None if data is None else json.dumps(data), headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def exercise(root, old, new, socketpair):
    install = root / "program"
    for name, data in runtime_files(old).items():
        path = install / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    versions = Releases(install, old, new, CANDIDATE)
    profile = root / "profile"
    credential_dir = root / "credentials"
    credential_dir.mkdir(mode=0o700)
    # Fictional inputs exercise the server's actual credential-loading path. No DAV request.
    for name, value in (
        ("icloud-user", "fixture@example.invalid"),
        ("icloud-password", "test-only"),
    ):
        (credential_dir / name).write_text(value)
    service = TrialService(root, profile, versions.runner, socketpair)
    with patch.dict(os.environ, service.env, clear=True), contextlib.chdir(root):
        session = asyncio.run(seed(profile, install / "code"))
    baseline_memory = memory(profile)
    try:
        service.restart()
        endpoint = service.health(BASE, old[LAUNCHER])
        pair = service.command("pair-calendar")
        status, result = request(
            endpoint,
            profile,
            "POST",
            "/v1/pair",
            data={"code": pair["code"], "deviceName": "Fixture phone"},
        )
        require(status == 200, "original pairing failed")
        token = result["data"]["token"]
        device = result["data"]["deviceID"]

        def verify_user():
            require(service.command("device") == {"deviceID": device}, "device changed")
            status, result = request(endpoint, profile, "GET", "/v1/status", token)
            require(status == 200, "previously paired phone rejected")
            status, result = request(
                endpoint, profile, "GET", "/v1/history?session_id=" + session, token
            )
            require(
                status == 200
                and [m["text"] for m in result["data"]["messages"]] == [QUESTION, ANSWER],
                "conversation did not survive",
            )
            require(memory(profile) == baseline_memory, "episodic memory or evidence changed")

        verify_user()
        for target in (CANDIDATE, BASE, CANDIDATE):
            versions.switch(target, service)
            verify_user()
            # The old device must still work after opening another pairing window.
            require("code" in service.command("pair-calendar"), "calendar credential disappeared")
            verify_user()
        require(service.command("revoke-device") == {"device": "revoked"}, "revocation failed")
        for target in (CANDIDATE, BASE):
            versions.switch(target, service)
            require(
                request(endpoint, profile, "GET", "/v1/status", token)[0] == 401,
                "old token accepted after revocation",
            )
        require(memory(profile) == baseline_memory, "rollback changed memory")
    finally:
        service.stop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--socketpair", action="store_true")
    args = parser.parse_args()
    old, _ = read_bundle(args.baseline, BASE)
    new, _ = read_bundle(args.candidate, CANDIDATE)
    with tempfile.TemporaryDirectory(prefix="satori-update-", dir="/tmp") as tmp:
        exercise(Path(tmp).resolve(), old, new, args.socketpair)
    print(
        json.dumps(
            {
                "baseline": BASE,
                "candidate": CANDIDATE,
                "profile": "synthetic",
                "platform": sys.platform,
                "control": "socketpair" if args.socketpair else "unix-socket",
                "same_device_and_tls": True,
                "history_and_memory": True,
                "fixture_calendar_credential_reused": True,
                "revoked_phone_rejected_after_rollback": True,
            }
        )
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["child"]:
        raise SystemExit(child())
    main()
