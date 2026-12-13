"""Exercise the same mobile TLS gateway, Mac enrollment bundle and owner IPC as deployment."""

import asyncio
import http.client
import json
import platform
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12
from phone import forwarded_identity
from phone_https import make_identity
from tests.test_server_runtime import REPOSITORY, prepared

from satori.desktop.mobile_gateway.private_store import PrivateStore
from satori.desktop.mobile_gateway.tls import prepare_tls
from satori.server.mobile_operator import MobileOperator
from satori.server.runtime import HeadlessRuntime


def test_remote_identity_requires_provisioned_phone_and_survives_restart(tmp_path, monkeypatch):
    host = "93.184.215.14"
    password = b"only-for-this-ephemeral-test"
    root, providers, *_ = prepared(tmp_path)
    # Use the same RSA + IP SAN certificate shape and trusted credential paths as the VPS.
    protected = tmp_path / "credentials"
    protected.mkdir()
    store = PrivateStore(tmp_path / "temporary-tls")
    server = prepare_tls(store, host)
    (protected / "https-server-cert").write_bytes(server.certificate.read_bytes())
    (protected / "https-server-key").write_bytes(server.private_key.read_bytes())
    store.close()
    for name in ("phone", "stranger"):
        folder = tmp_path / name
        make_identity(folder, password, name)
        bundle = (folder / "client.p12").read_bytes()
        assert {f.name for f in folder.iterdir()} == {
            "ca.pem",
            "client.pem",
            "client.p12",
            "device",
        }
        with pytest.raises(ValueError, match=r"(?i)password|pkcs12"):
            pkcs12.load_key_and_certificates(bundle, b"wrong")
        key, cert, _ = pkcs12.load_key_and_certificates(bundle, password)
        (folder / "key.pem").write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        (folder / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (protected / "https-client-ca").write_bytes((tmp_path / "phone/ca.pem").read_bytes())
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(protected))
    monkeypatch.setenv("SATORI_HTTPS_HOST", host)
    identity = forwarded_identity()
    assert identity.sha256 == server.sha256

    async def run():
        token = None
        for cycle in range(2):
            runtime = HeadlessRuntime(
                root, REPOSITORY, providers=providers, mobile_calendar_only=True
            )
            await runtime.start()
            operator = MobileOperator(
                runtime,
                root / "mobile-remote",
                timezone="Europe/Moscow",
                port=0,
                private_bind="127.0.0.1",
                calendar_http=None,
                forwarded_identity=identity,
            )
            operator.gateway.start()
            port = operator.gateway.port

            def request(who, path, body=None, bearer=None, *, port=port):
                context = ssl.create_default_context(cafile=str(protected / "https-server-cert"))
                context.minimum_version = ssl.TLSVersion.TLSv1_3
                if who:
                    context.load_cert_chain(tmp_path / who / "cert.pem", tmp_path / who / "key.pem")
                client = http.client.HTTPSConnection(host, timeout=4, context=context)
                try:
                    raw = socket.create_connection(("127.0.0.1", port), timeout=4)
                    client.sock = context.wrap_socket(raw, server_hostname=host)
                    headers = {"Content-Type": "application/json"}
                    if bearer:
                        headers["Authorization"] = "Bearer " + bearer
                    client.request(
                        "POST" if body else "GET",
                        path,
                        body=json.dumps(body) if body else None,
                        headers=headers,
                    )
                    res = client.getresponse()
                    return res.status, json.loads(res.read())
                finally:
                    client.close()

            try:
                assert operator.gateway.endpoint() == {
                    "endpoint": f"https://{host}:443",
                    "sha256": server.sha256,
                }
                if cycle == 0:
                    # A cellular handshake may span two TCP writes separated by a retransmission.
                    def delayed_client_hello(port=port):
                        tls = ssl.create_default_context(
                            cafile=str(protected / "https-server-cert")
                        )
                        tls.minimum_version = ssl.TLSVersion.TLSv1_3
                        outgoing = ssl.MemoryBIO()
                        session = tls.wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname=host)
                        with pytest.raises(ssl.SSLWantReadError):
                            session.do_handshake()
                        hello = outgoing.read()
                        with socket.create_connection(("127.0.0.1", port), timeout=6) as channel:
                            channel.sendall(hello[:-152])
                            time.sleep(3.5)
                            channel.sendall(hello[-152:])
                            assert channel.recv(1) == b"\x16"

                    await asyncio.to_thread(delayed_client_hello)
                for unauthorized in (None, "stranger"):
                    with pytest.raises(
                        (ssl.SSLError, ConnectionError, http.client.RemoteDisconnected)
                    ):
                        await asyncio.to_thread(request, unauthorized, "/v1/status", None, token)
                code, _ = await asyncio.to_thread(request, "phone", "/v1/status")
                assert code == 401
                if cycle == 0:
                    code = (await operator.execute('{"operation":"pair"}'))["code"]
                    status, result = await asyncio.to_thread(
                        request, "phone", "/v1/pair", {"code": code, "deviceName": "Fixture"}
                    )
                    assert status == 200
                    token = result["data"]["token"]
                status, result = await asyncio.to_thread(
                    request, "phone", "/v1/status", None, token
                )
                assert status == 200
                assert result["data"]["ready"]
            finally:
                await operator.gateway.close()
                await runtime.close()

    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "darwin", reason="Uses Apple's URLSession and Security APIs")
def test_native_streaming_request_uses_pinned_delegate(tmp_path):
    ios = Path(__file__).resolve().parents[2] / "clients/ios"
    compile_swift = [
        "xcrun",
        "swiftc",
        "-swift-version",
        "5",
        "-parse-as-library",
        "-module-cache-path",
        str(tmp_path / "cache"),
        "-target",
        f"{platform.machine()}-apple-macos14.0",
    ]
    subprocess.run(
        [
            *compile_swift,
            "-emit-module",
            "-emit-library",
            "-static",
            "-module-name",
            "MobileDomain",
            *sorted((ios / "Sources/MobileDomain").glob("*.swift")),
            "-o",
            "libMobileDomain.a",
        ],
        cwd=tmp_path,
        check=True,
    )
    (tmp_path / "Probe.swift").write_text(
        """import MobileDomain
        @main struct Probe {
            static func main() async throws {
                let args = CommandLine.arguments
                let endpoint = try PairedEndpoint(url: args[1], fingerprint: args[2])
                do {
                    let api = MobileAPI(endpoint: endpoint)
                    _ = try await api.call(MobileStatus.self, path: "/v1/status")
                } catch MobileErrorCode.unauthorized {
                    print("authenticated-server")
                } catch MobileClientError.certificate {
                    print("invalid-pin")
                }
            }
        }
        """
    )
    subprocess.run(
        [
            *compile_swift,
            "-I",
            ".",
            "-L",
            ".",
            "-lMobileDomain",
            ios / "App/MobileTransport.swift",
            "Probe.swift",
            "-o",
            "probe",
        ],
        cwd=tmp_path,
        check=True,
    )
    store = PrivateStore(tmp_path / "tls")
    try:
        identity = prepare_tls(store, "127.0.0.1")

        async def check():
            requests = []

            async def respond(reader, writer):
                try:
                    header = await reader.readuntil(b"\r\n\r\n")
                    requests.append(header.splitlines()[0])
                    data = b'{"ok":false,"error":{"code":"unauthorized","retryable":false}}'
                    writer.write(
                        b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\n"
                        + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                        + data
                    )
                    await writer.drain()
                finally:
                    writer.close()

            async with await asyncio.start_server(
                respond, "127.0.0.1", 0, ssl=identity.server_context()
            ) as server:
                port = server.sockets[0].getsockname()[1]
                for pin, expected in [
                    (identity.sha256, b"authenticated-server"),
                    ("0" * 64, b"invalid-pin"),
                ]:
                    proc = await asyncio.create_subprocess_exec(
                        tmp_path / "probe",
                        f"https://127.0.0.1:{port}",
                        pin,
                        stdout=asyncio.subprocess.PIPE,
                    )
                    out, _ = await asyncio.wait_for(proc.communicate(), 40)
                    assert proc.returncode == 0
                    assert out.strip() == expected
                assert requests == [b"GET /v1/status HTTP/1.1"]

        asyncio.run(check())
    finally:
        store.close()
