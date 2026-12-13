"""Run one read-only mobile Satori owner and an owner-only Unix control socket."""

import argparse
import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import signal
import socket
import stat
import struct
import sys
from pathlib import Path

DEFAULT_PROFILE = Path("/var/lib/satori-mobile/profile")
DEFAULT_CONTROL = Path("/run/satori-mobile/control.sock")
DEFAULT_CODE = Path(__file__).resolve().parent / "code"
LAUNCHER_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def private_parent(path):
    parent = path.parent
    s = parent.lstat()
    if (
        parent.resolve() != parent
        or not stat.S_ISDIR(s.st_mode)
        or s.st_uid != os.geteuid()
        or stat.S_IMODE(s.st_mode) != 0o700
    ):
        raise ValueError("private_control_directory_required")


@contextlib.contextmanager
def control_listener(path):
    private_parent(path)
    lock = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.lexists(path):
            stale = path.lstat()
            if not stat.S_ISSOCK(stale.st_mode) or stale.st_uid != os.geteuid():
                raise ValueError("control_address_in_use")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    if not os.path.samestat(stale, path.lstat()):
                        raise ValueError("control_path_changed") from None
                    path.unlink()
                else:
                    raise ValueError("control_address_in_use")
        listener.bind(str(path))
        bound = path.lstat()
        path.chmod(0o600)
        listener.listen(8)
        listener.setblocking(False)
        yield listener
    finally:
        listener.close()
        if bound is not None and os.path.lexists(path) and os.path.samestat(bound, path.lstat()):
            path.unlink()
        os.close(lock)


def source_credentials():
    from uuid import NAMESPACE_URL, uuid5

    from satori.infrastructure.assistant.caldav_transport import (
        CalDAVCredentials,
        ICloudHTTPSCalDAVTransport,
    )

    location = os.getenv("CREDENTIALS_DIRECTORY")
    if not location:
        return None
    base = Path(location)
    user, password = base / "icloud-user", base / "icloud-password"
    if not user.exists() and not password.exists():
        return None

    def read(path):
        with path.open("rb") as stream:
            raw = stream.read(514)
        if not 0 < len(raw) <= 513:
            raise ValueError("invalid_calendar_credential")
        return raw.decode().removesuffix("\n")

    credentials = CalDAVCredentials(read(user), read(password))
    credentials.authorization()
    account = str(uuid5(NAMESPACE_URL, "satori/icloud/" + credentials.username.casefold()))
    return account, ICloudHTTPSCalDAVTransport(lambda: credentials)


async def init_empty(args):
    from satori.desktop.backend import DesktopBackend

    if not args.profile.is_absolute() or args.profile.parent.resolve() != args.profile.parent:
        raise ValueError("absolute_profile_required")
    args.profile.mkdir(mode=0o700, exist_ok=False)
    backend = DesktopBackend(args.profile, args.repository)
    try:
        backend.open()
        backend.activate()
        backend.new_session()
    finally:
        await backend.close()
    print("fresh_profile_initialized")


async def wait_control(path, accept, stop):
    with control_listener(path) as listener:
        async with await asyncio.start_unix_server(accept, sock=listener, limit=8192):
            print("mobile_calendar_service_ready", flush=True)
            await stop.wait()


async def run(args):
    from satori.server.mobile_operator import MobileOperator
    from satori.server.runtime import HeadlessRuntime

    runtime = HeadlessRuntime(args.profile, args.repository, mobile_calendar_only=True)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await runtime.start()
    operator = None
    handlers = set()
    try:
        operator = MobileOperator(
            runtime,
            args.profile / "server-mobile",
            timezone=args.timezone,
            port=args.port,
            private_bind=args.bind,
            calendar_http=source_credentials(),
        )
        operator.gateway.start()
        lock = asyncio.Lock()

        async def handle(reader, writer):
            try:
                if sys.platform.startswith("linux"):
                    raw = writer.get_extra_info("socket").getsockopt(
                        socket.SOL_SOCKET, socket.SO_PEERCRED, 12
                    )
                    _, uid, _ = struct.unpack("3i", raw)
                    if uid not in (0, os.geteuid()):
                        return
                async with asyncio.timeout(5):
                    line = await reader.readline()
                if not line.endswith(b"\n") or len(line) > 8192:
                    raise ValueError("invalid_record")
                async with lock:
                    if stop.is_set():
                        raise ValueError("stopping")
                    if json.loads(line) == {"operation": "release"}:
                        result = {"launcher_sha256": LAUNCHER_SHA256}
                    else:
                        result = await operator.execute(line.decode("utf-8"))
            except Exception:
                result = {"error": "operator_request_rejected"}
            finally:
                if not writer.is_closing():
                    try:
                        if "result" in locals():
                            writer.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")
                            async with asyncio.timeout(5):
                                await writer.drain()
                    except (OSError, TimeoutError):
                        pass
                    writer.close()
                    with contextlib.suppress(OSError):
                        await writer.wait_closed()

        def accept(reader, writer):
            if len(handlers) >= 8 or stop.is_set():
                writer.close()
                return
            task = loop.create_task(handle(reader, writer))
            handlers.add(task)
            task.add_done_callback(handlers.discard)

        await wait_control(args.control, accept, stop)
        if handlers:
            await asyncio.gather(*handlers, return_exceptions=True)
    finally:
        if operator is not None:
            operator.revoke_calendar()
            await operator.gateway.close()
        await runtime.close()


def ctl(args):
    command = (
        sys.stdin.readline(8193)
        if args.command == "-"
        else json.dumps({"operation": args.command}) + "\n"
    )
    data = command.encode()
    if not data.endswith(b"\n") or len(data) > 8192:
        raise ValueError("invalid_record")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(90)
        conn.connect(str(args.control))
        conn.sendall(data)
        with conn.makefile("rb") as response:
            line = response.readline(1000001)
    if not line.endswith(b"\n") or len(line) > 1000000:
        raise ValueError("invalid_response")
    result = json.loads(line)
    print(json.dumps(result, ensure_ascii=False))
    return int("error" in result)


def main():
    parser = argparse.ArgumentParser(description="Satori Linux mobile calendar service")
    parser.add_argument("--repository", type=Path, default=DEFAULT_CODE)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--control", type=Path, default=DEFAULT_CONTROL)
    sub = parser.add_subparsers(dest="operation", required=True)
    sub.add_parser("init-empty", help="Create one new profile at an absent path")
    cmd = sub.add_parser("ctl")
    cmd.add_argument("command", help="Operator action or '-' for one JSON record on stdin")
    server = sub.add_parser("serve")
    server.add_argument(
        "--calendar-only", action="store_true", help="This service always runs without a model"
    )
    server.add_argument("--bind", default=os.getenv("SATORI_MOBILE_BIND", "127.0.0.1"))
    server.add_argument("--port", type=int, default=os.getenv("SATORI_MOBILE_PORT", "8766"))
    server.add_argument("--timezone", default=os.getenv("SATORI_MOBILE_TIMEZONE", "Europe/Moscow"))
    args = parser.parse_args()
    os.umask(0o077)
    if args.operation == "ctl":
        return ctl(args)
    sys.path.insert(0, str(args.repository / "src"))
    if args.operation == "init-empty":
        asyncio.run(init_empty(args))
    else:
        asyncio.run(run(args))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("satori_service_failed (" + type(exc).__name__ + ")", file=sys.stderr)
        raise SystemExit(1) from None
