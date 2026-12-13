# ruff: noqa: RUF001 - owner-facing prompts.
"""Provision an app-specific HTTPS client identity over USB and the existing MFA SSH route."""

import argparse
import base64
import fcntl
import getpass
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import connect  # noqa: E402
import phone_https_usb  # noqa: E402
import prepare_iphone  # noqa: E402

BUNDLE = "local.satori.sourcestrial"
PROFILE_NAME = "Satori-HTTPS.json"


def make_identity(folder, password, device):
    """Commit the trusted CA and encrypted PKCS#12 together. Signing keys are ephemeral."""
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        root = Path(tmp)

        modern = Path("/opt/homebrew/opt/openssl@3/bin/openssl")
        binary = str(modern) if modern.is_file() else "/usr/bin/openssl"

        def openssl(*args, password_input=None):
            subprocess.run(
                [binary, *args],
                cwd=root,
                check=True,
                input=password_input,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        common = "[req]\nprompt=no\ndistinguished_name=dn\n[dn]\nCN=Satori iPhone"
        (root / "ca.conf").write_text(
            common + " enrollment\n[ca]\nbasicConstraints=critical,CA:TRUE,pathlen:0\n"
            "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n"
        )
        (root / "client.conf").write_text(
            common + "\n[client]\nbasicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\nextendedKeyUsage=clientAuth\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
        )
        openssl(
            "req",
            "-new",
            "-x509",
            "-newkey",
            "rsa:3072",
            "-nodes",
            "-sha256",
            "-days",
            "730",
            "-config",
            "ca.conf",
            "-extensions",
            "ca",
            "-keyout",
            "ca.key",
            "-out",
            "ca.pem",
        )
        openssl(
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-sha256",
            "-config",
            "client.conf",
            "-keyout",
            "client.key",
            "-out",
            "request.pem",
        )
        openssl(
            "x509",
            "-req",
            "-in",
            "request.pem",
            "-CA",
            "ca.pem",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-days",
            "365",
            "-sha256",
            "-extfile",
            "client.conf",
            "-extensions",
            "client",
            "-out",
            "client.pem",
        )
        openssl("verify", "-purpose", "sslclient", "-CAfile", "ca.pem", "client.pem")
        openssl(
            "pkcs12",
            "-export",
            "-inkey",
            "client.key",
            "-in",
            "client.pem",
            "-certfile",
            "ca.pem",
            "-keypbe",
            "PBE-SHA1-3DES",
            "-certpbe",
            "PBE-SHA1-3DES",
            *(["-iter", "100000"] if modern.is_file() else ["-maciter"]),
            "-passout",
            "stdin",
            "-out",
            "client.p12",
            password_input=password + b"\n",
        )
        ready = root / "ready"
        ready.mkdir(mode=0o700)
        for name in ("ca.pem", "client.pem", "client.p12"):
            (root / name).rename(ready / name)
        (ready / "device").write_text(device)
        ready.rename(folder)


def select_iphone():
    result = subprocess.check_output(["xcrun", "xcdevice", "list", "--timeout", "8"], text=True)
    devices = [
        d
        for d in json.loads(result)
        if d.get("available")
        and not d.get("simulator")
        and d.get("platform") == "com.apple.platform.iphoneos"
        and str(d.get("modelCode", "")).startswith("iPhone")
    ]
    if not devices:
        raise connect.UserError("Подключи и разблокируй iPhone, затем запусти мастер снова.")
    if len(devices) > 1:
        for n, device in enumerate(devices, 1):
            print(n, device["name"])
        raw = input("Номер твоего iPhone: ").strip()
        if not raw.isascii() or not raw.isdecimal() or not 1 <= int(raw) <= len(devices):
            raise connect.UserError("Выбери один iPhone.")
        return devices[int(raw) - 1]["identifier"]
    return devices[0]["identifier"]


def install_app(device, workspace):
    with (workspace / "iphone-build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        build_and_install(device, workspace)


def build_and_install(device, workspace):
    project = prepare_iphone.prepare(prepare_iphone.TARGET)
    build = workspace / "Build"
    print("Собираю и устанавливаю обновление «Сатори Тест».", flush=True)
    subprocess.run(
        [
            "xcodebuild",
            "-quiet",
            "-project",
            project,
            "-scheme",
            "Satori",
            "-configuration",
            "Debug",
            "-destination",
            "generic/platform=iOS",
            "-derivedDataPath",
            build,
            "-allowProvisioningUpdates",
            "build",
        ],
        check=True,
    )
    app = build / "Build/Products/Debug-iphoneos/Satori.app"
    subprocess.run(
        ["xcrun", "devicectl", "device", "install", "app", "--device", device, app], check=True
    )


def setup_server(conn, host, ip, ca):
    script = (HERE / "phone_https_server.sh").read_text()
    with connect.admin.staging(conn) as stage:
        remote_ca = stage + "/client.pem"
        connect.admin.remote(conn, "umask 077 && cat > " + shlex.quote(remote_ca), input=ca)
        command = shlex.join(
            [
                "sudo",
                "-k",
                "--",
                "/bin/bash",
                "-c",
                script,
                "satori-https",
                host,
                ip,
                remote_ca,
                hashlib.sha256(ca).hexdigest(),
            ]
        )
        connect.admin.remote(conn, command, interactive=True)


def provision(workspace):
    address, hostname = connect.admin.host_profile(connect.admin.DEFAULT_FOLDER)
    ip = ipaddress.IPv4Address(address)
    if not ip.is_global or ip.is_multicast:
        raise connect.UserError("Для этого режима нужен публичный IPv4 твоего VPS.")
    device = select_iphone()
    identity = workspace / str(ip)
    if not identity.exists():
        print("Придумай пароль профиля. Он понадобится один раз для импорта на iPhone.")
        password = getpass.getpass("Пароль профиля (от 16 символов): ")
        if (
            len(password) < 16
            or len(password.encode()) > 200
            or any(c in password for c in "\r\n\0")
            or password != getpass.getpass("Повтори пароль: ")
        ):
            raise connect.UserError("Пароли должны совпадать и содержать от 16 символов.")
        make_identity(identity, password.encode(), device)
        del password
    if (identity / "device").read_text() != device:
        raise connect.UserError("Профиль закреплён за другим iPhone. Выбери исходный телефон.")
    if subprocess.run(
        ["/usr/bin/openssl", "x509", "-in", identity / "client.pem", "-noout", "-checkend", "0"],
        stdout=subprocess.DEVNULL,
    ).returncode:
        raise connect.UserError("Истёк сертификат iPhone. Требуется перевыпуск профиля.")
    ca = (identity / "ca.pem").read_bytes()
    encrypted = (identity / "client.p12").read_bytes()
    install_app(device, workspace)
    with connect.admin.session(str(ip), connect.admin.ADMIN) as conn:
        connect.install(conn, hostname)
        status = connect.rpc(conn, "ping")
        if not status["telegram_configured"]:
            raise connect.UserError(
                "Сначала подключи выбранный Telegram в мастере тестовых аккаунтов."
            )
        if not status["phone_configured"]:
            user = input("Apple ID выбранного календаря: ").strip()
            password = getpass.getpass("Пароль приложения Apple: ")
            connect.rpc(conn, "phone-setup", bind="127.0.0.1", user=user, password=password)
        setup_server(conn, hostname, str(ip), ca)
        endpoint = connect.rpc(conn, "phone-command", command={"operation": "endpoint"})
        if endpoint.get("endpoint") != f"https://{ip}:443" or not re.fullmatch(
            "[0-9a-f]{64}", endpoint.get("sha256", "")
        ):
            raise connect.UserError("VPS не подтвердил ожидаемый HTTPS-вход.")
        with tempfile.TemporaryDirectory(dir=workspace) as tmp:
            profile = Path(tmp) / PROFILE_NAME
            profile.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "url": endpoint["endpoint"],
                        "sha256": endpoint["sha256"],
                        "pkcs12": base64.b64encode(encrypted).decode(),
                    }
                )
            )
            subprocess.run(
                [
                    "xcrun",
                    "devicectl",
                    "device",
                    "copy",
                    "to",
                    "--device",
                    device,
                    "--domain-type",
                    "appDataContainer",
                    "--domain-identifier",
                    BUNDLE,
                    "--source",
                    profile,
                    "--destination",
                    "Documents/" + PROFILE_NAME,
                ],
                check=True,
            )
        print(
            "На iPhone открой Сатори Тест → Настройки → Импортировать профиль с Mac. "
            "Введи пароль профиля."
        )
        connect.phone_trial(conn, {"phone_configured": True}, imported=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--diagnose", action="store_true", help="Наблюдать одну попытку HTTPS на VPS"
    )
    modes.add_argument(
        "--trace-iphone", action="store_true", help="Сравнить одну попытку с iPhone и с VPS"
    )
    modes.add_argument(
        "--repair-https", action="store_true", help="Обновить сервер и проверить соединение iPhone"
    )
    modes.add_argument(
        "--test-mss", action="store_true", help="Проверить меньшие TCP-сегменты для HTTPS Сатори"
    )
    modes.add_argument(
        "--update-app", action="store_true", help="Обновить приложение на прежнем iPhone"
    )
    modes.add_argument(
        "--alternate", action="store_true", help="Проверить запасной защищённый вход на том же VPS"
    )
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise connect.UserError("Запусти мастер в Терминале владельца на Mac.")
    if args.diagnose or args.repair_https or args.test_mss or args.trace_iphone:
        address, host = connect.admin.host_profile(connect.admin.DEFAULT_FOLDER)
        ip = str(ipaddress.IPv4Address(address))
        script = (HERE / "phone_https_observe.sh").read_text()
        trace = (HERE / "phone_https_trace.py").read_text()
        entry = (HERE / "phone_https_segments.sh").read_text() if args.test_mss else script
        nonce = secrets.token_hex(8) if args.trace_iphone else ""
        command = shlex.join(
            [
                "sudo",
                "-k",
                "--",
                "/bin/bash",
                "-c",
                entry,
                "satori-https",
                host,
                ip,
                trace,
                *([script] if args.test_mss else []),
                *([nonce] if args.trace_iphone else []),
            ]
        )
        with connect.admin.session(ip, connect.admin.ADMIN) as conn:
            if args.repair_https:

                def endpoint():
                    return connect.rpc(conn, "phone-command", command={"operation": "endpoint"})

                before = endpoint()
                if before.get("endpoint") != f"https://{ip}:443" or not re.fullmatch(
                    "[0-9a-f]{64}", before.get("sha256", "")
                ):
                    raise connect.UserError("Сначала настрой публичный вход для iPhone.")
                connect.install(conn, host)
                if endpoint() != before:
                    raise connect.UserError("После обновления изменился адрес или сертификат.")
                print("Сервер обновлён. Адрес и сертификат прежние.", flush=True)
            if args.trace_iphone:
                device = select_iphone()
                with phone_https_usb.observe(device, ip, nonce):
                    connect.admin.remote(conn, command, interactive=True)
            else:
                connect.admin.remote(conn, command, interactive=True)
        return
    os.umask(0o077)
    workspace = Path.home() / "Library/Application Support/Satori Mobile HTTPS"
    workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    if workspace.is_symlink() or workspace.stat().st_mode & 0o077:
        raise connect.UserError("Каталог профилей должен быть личным каталогом владельца (0700).")
    if args.update_app or args.alternate:
        address, host = connect.admin.host_profile(connect.admin.DEFAULT_FOLDER)
        ip = str(ipaddress.IPv4Address(address))
        marker = workspace / ip / "device"
        device = select_iphone()
        if not marker.is_file() or marker.read_text() != device:
            raise connect.UserError("Подключи iPhone, для которого был создан профиль HTTPS.")
        install_app(device, workspace)
        if args.alternate:
            script = (HERE / "phone_https_alternate.sh").read_text()
            entry = (HERE / "phone_https_entry.py").read_text()
            with connect.admin.session(ip, connect.admin.ADMIN) as conn:
                current = connect.rpc(conn, "phone-command", command={"operation": "endpoint"})
                if current.get("endpoint") != f"https://{ip}:443":
                    raise connect.UserError("Сначала настрой основной HTTPS-вход на этом VPS.")
                command = shlex.join(
                    [
                        "sudo",
                        "-k",
                        "--",
                        "/bin/bash",
                        "-c",
                        script,
                        "satori-alternate",
                        host,
                        ip,
                        entry,
                    ]
                )
                try:
                    connect.admin.remote(conn, command, interactive=True)
                except subprocess.CalledProcessError as exc:
                    if exc.returncode == 20:
                        return
                    raise
                connect.phone_trial(conn, {"phone_configured": True}, imported=True)
        else:
            print("Обновление установлено. Открой Сатори Тест → Настройки → Проверить HTTPS.")
        return
    with (workspace / "setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        provision(workspace)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("Настройка остановлена.")
    except (connect.UserError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            sys.exit(f"Команда {Path(str(exc.cmd[0])).name} завершилась с кодом {exc.returncode}.")
        sys.exit(str(exc))
