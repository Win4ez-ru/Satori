"""Socket-activated Satori test-account owner. No public listener or content logs."""

import contextlib
import fcntl
import json
import os
import signal
import socket
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
# The test service explicitly uses the distro crypto package and existing Satori runtime.
sys.path[:0] = [str(HERE), str(HERE / "vendor"), str(HERE / "code/src")]
sys.path.append("/usr/lib/python3/dist-packages")

from accounts import Gmail, SourceError, Vault, need  # noqa: E402
from phone import Phone  # noqa: E402
from telegram_source import Telegram  # noqa: E402


def dispatch(data, gmail, telegram, phone=None):
    need(isinstance(data, dict), "invalid_command")
    op = data.get("op")
    signatures = {
        "ping": (),
        "gmail-enroll": ("form", "expected_account"),
        "gmail-check": (),
        "gmail-disconnect": (),
        "tg-enroll": ("api_id", "api_hash"),
        "tg-state": (),
        "tg-login": ("field", "value"),
        "tg-select": ("handle",),
        "tg-recover": ("handle",),
        "tg-chats": (),
        "tg-meeting": (),
        "tg-disconnect": (),
        "restart-trial": (),
        "phone-setup": ("bind", "user", "password"),
        "phone-command": ("command",),
        "phone-forget": (),
    }
    need(
        isinstance(op, str) and op in signatures and set(data) == {"op", *signatures[op]},
        "invalid_command",
    )
    if op == "ping":
        return {
            "service": "satori-source-trial",
            "pid": os.getpid(),
            "release": HERE.name,
            "telegram_lookup_by_name": True,
            "gmail_configured": "gmail" in gmail.vault.values,
            "telegram_configured": "telegram" in telegram.vault.values,
            "phone_configured": "phone" in telegram.vault.values,
        }
    if op == "gmail-enroll":
        return gmail.enroll(data["form"], data["expected_account"])
    if op == "gmail-check":
        return gmail.check()
    if op == "gmail-disconnect":
        return gmail.disconnect()
    if op == "tg-enroll":
        return telegram.enroll(data["api_id"], data["api_hash"])
    if op == "tg-state":
        return telegram.state()
    if op == "tg-login":
        return telegram.login(data["field"], data["value"])
    if op == "tg-select":
        return telegram.select(data["handle"])
    if op == "tg-recover":
        return telegram.recover(data["handle"])
    if op == "tg-chats":
        return telegram.chats()
    if op == "tg-meeting":
        return telegram.read_meeting()
    if op == "tg-disconnect":
        return telegram.disconnect()
    if op == "phone-setup":
        return phone.configure(data["bind"], data["user"], data["password"])
    if op == "phone-command":
        return phone.command(data["command"])
    if op == "phone-forget":
        try:
            phone.command({"operation": "revoke-device"})
        finally:
            phone.vault.set("phone", None)
            phone.wait(phone.halt())
        return {"disconnected": True}
    return {"restarting": True}


def serve():
    def shutdown(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    need(
        os.environ.get("LISTEN_FDS") == "1" and os.environ.get("LISTEN_PID") == str(os.getpid()),
        "socket_activation_required",
    )
    root = Path(os.environ["STATE_DIRECTORY"]).resolve(strict=True)
    with (root / "owner.lock").open("a") as lock, socket.socket(fileno=3) as listener:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        key = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "accounts-key").read_bytes()
        vault = Vault(root, key)
        gmail, telegram = Gmail(vault), Telegram(vault)
        lock = threading.Lock()
        phone = Phone(vault, telegram, lock, HERE / "code")
        try:
            if "phone" in vault.values:
                if os.environ.get("SATORI_HTTPS_HOST"):
                    phone.resume()
                else:
                    with contextlib.suppress(Exception):
                        phone.resume()
            while True:
                client, _ = listener.accept()
                with client:
                    client.settimeout(10)
                    try:
                        with client.makefile("rb") as rd:
                            line = rd.readline(32769)
                        need(len(line) <= 32768 and line.endswith(b"\n"), "invalid_command")
                        data = json.loads(line)
                        serial = isinstance(data, dict) and (
                            str(data.get("op", "")).startswith("tg-")
                            or data.get("op") == "restart-trial"
                        )
                        with lock if serial else contextlib.nullcontext():
                            response = dispatch(data, gmail, telegram, phone)
                    except SourceError as err:
                        response = {"error": err.args[0]}
                    except Exception:
                        response = {"error": "provider_or_configuration_error"}
                    with contextlib.suppress(OSError):
                        client.sendall(json.dumps(response).encode() + b"\n")
                    if response.get("restarting") is True:
                        return
        finally:
            phone.close()
            telegram.close()


if __name__ == "__main__":
    os.umask(0o077)
    try:
        serve()
    except Exception:
        sys.exit("satori source trial failed")
