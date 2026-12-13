"""Interactive Mac entry point for named admin enrollment and project maintenance."""

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
DEFAULT_FOLDER = (
    SOURCE
    if (SOURCE / "ssh-target.json").is_file()
    else (SOURCE.parents[2] / "var/artifacts/daily-assistant-20261118/studio-server-20261127")
)
ADMIN = "satori-admin"
DIGEST = "507775e21254e7e3ffb24c88f498243350070f044f63aeb8589782195d5dcdf8"
UPDATE_DIGEST = "236225728582d3cc9d1b9ff07a18abbdc3a2f7f80c8ab3b22354ff8bce5f8c75"
KEY = Path.home() / ".ssh/studio_key"
CONTROL_PERSIST = "ControlPersist=300"


def stop(message):
    raise RuntimeError(message)


def run(argv, **options):
    return subprocess.run(argv, check=True, **options)


def save(folder, name, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as output:
        json.dump(data, output, indent=2)
        output.write("\n")
    os.replace(output.name, folder / name)


def host_profile(folder):
    data = json.loads((folder / "ssh-target.json").read_text())
    if not all(
        re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", data[k]) for k in ("hostname", "address")
    ):
        stop("Некорректный профиль сервера")
    return data["address"], data["hostname"]


def base(address, user, control):
    return [
        "/usr/bin/ssh",
        "-F",
        "/dev/null",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ConnectionAttempts=1",
        "-i",
        str(KEY),
        "-S",
        str(control),
    ]


@contextlib.contextmanager
def session(address, user):
    # Fresh authentication per operation. A private temporary socket is closed on exit.
    with tempfile.TemporaryDirectory(prefix="sa-", dir="/tmp") as tmp:
        argv = base(address, user, Path(tmp) / "s")
        target = user + "@" + address
        run([*argv, "-M", "-o", CONTROL_PERSIST, "-fN", target])
        try:
            yield argv, target
        finally:
            subprocess.run([*argv, "-O", "exit", target], capture_output=True)


def remote(conn, command, interactive=False, *, renew_session=False, **opts):
    argv, target = conn
    # With auto, OpenSSH can authenticate on the owner's TTY before sending the
    # command if the private socket expired. Remote stdin remains the RPC body.
    auth = (
        ["-o", "ControlMaster=auto", "-o", CONTROL_PERSIST, "-o", "BatchMode=no"]
        if renew_session
        else ["-o", "BatchMode=yes"]
    )
    return run([*argv, "-tt" if interactive else "-T", *auth, target, command], **opts)


def key_only_denied(address, user):
    cmd = [
        *base(address, user, "none"),
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "PreferredAuthentications=publickey",
        "-o",
        "ControlMaster=no",
        user + "@" + address,
        "true",
    ]
    result = subprocess.run(cmd, capture_output=True, env={**os.environ, "LC_ALL": "C"})
    if result.returncode != 255 or b"Permission denied" not in result.stderr:
        stop("Отказ в отдельном входе только по ключу не подтверждён для " + user)


def server_code(operation, hostname, *args):
    payload = (SOURCE / "enroll_ssh_admin.py").read_text()
    return shlex.join(["/usr/bin/python3", "-I", "-B", "-c", payload, operation, hostname, *args])


def sudo(command):
    return 'sudo -k -- /usr/bin/env SSH_CONNECTION="$SSH_CONNECTION" ' + command


def verify_admin(conn):
    remote(
        conn,
        'test "$(id -un)" = satori-admin && ! sudo -kn -- /usr/bin/true 2>/dev/null '
        "&& sudo -k -- /usr/bin/id -u | grep -qx 0",
        interactive=True,
    )


def verify_report(report):
    policy = report.get("ssh_admin_from_this_connection") or {}
    if (
        policy.get("authenticationmethods") != "publickey,keyboard-interactive:pam"
        or policy.get("passwordauthentication") != "no"
        or policy.get("kbdinteractiveauthentication") != "yes"
    ):
        stop("Отчёт сервера не подтвердил два обязательных фактора для администратора")


def enroll(address, hostname, folder):
    key = KEY.with_suffix(".pub").read_text().strip().split()
    pub = " ".join(key[:2])
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]{40,160}", pub):
        stop("Открытый ключ студии отличается от проверенного формата")
    with session(address, "root") as previous:
        remote(previous, server_code("enroll", hostname, pub), interactive=True)
        print(
            "Введи свежий код из приложения на iPhone, затем пароль sudo.",
            flush=True,
        )
        key_only_denied(address, ADMIN)
        with session(address, ADMIN) as new:
            verify_admin(new)
            verify_report(maintenance(new, folder, hostname, "audit"))
        save(
            folder,
            "ssh-admin-verified.json",
            {
                "hostname": hostname,
                "admin": ADMIN,
                "verified_at": int(time.time()),
                "key_only_denied": True,
                "sudo_verified": True,
            },
        )
    print("Вход по ключу и коду и обслуживание проверены. Прямой root пока сохранён.")


@contextlib.contextmanager
def staging(conn):
    stage = remote(
        conn, "umask 077 && mktemp -d /tmp/satori-admin.XXXXXXXX", stdout=subprocess.PIPE, text=True
    ).stdout.strip()
    if not re.fullmatch(r"/tmp/satori-admin\.[A-Za-z0-9]{8}", stage):
        stop("Неожиданный временный каталог")
    try:
        yield stage
    finally:
        try:
            remote(conn, "rm -rf -- " + stage)
        except (OSError, subprocess.SubprocessError):
            print("Временный каталог операции остался на сервере.", file=sys.stderr)


def rehearse_update(conn, folder):
    local_tools = (
        SOURCE
        if (SOURCE / "rehearse_update.py").is_file()
        else (SOURCE.parents[2] / "deployment/mobile-linux")
    )
    sources = {
        "update.py": local_tools / "update.py",
        "rehearse_update.py": local_tools / "rehearse_update.py",
        "payload.tar.gz": folder / "payload.tar.gz",
        "profile-update.tar.gz": folder / "profile-update.tar.gz",
    }
    for key, expected in (("payload.tar.gz", DIGEST), ("profile-update.tar.gz", UPDATE_DIGEST)):
        if hashlib.sha256(sources[key].read_bytes()).hexdigest() != expected:
            stop("Контрольная сумма комплекта отличается")
    with staging(conn) as stage:
        for name, path in sources.items():
            with path.open("rb") as source:
                remote(conn, "umask 077 && cat > " + stage + "/" + name, stdin=source)
        cmd = (
            "cd " + stage + " && umask 077 && "
            "/opt/satori-mobile/venv/bin/python -I -B ./rehearse_update.py "
            "payload.tar.gz profile-update.tar.gz"
        )
        result = json.loads(remote(conn, cmd, stdout=subprocess.PIPE).stdout)
    checks = (
        "same_device_and_tls",
        "history_and_memory",
        "fixture_calendar_credential_reused",
        "revoked_phone_rejected_after_rollback",
    )
    if (
        result.get("baseline") != DIGEST
        or result.get("candidate") != UPDATE_DIGEST
        or result.get("platform") != "linux"
        or result.get("profile") != "synthetic"
        or result.get("control") != "unix-socket"
        or not all(result.get(k) is True for k in checks)
    ):
        stop("Сервер не подтвердил обновление и откат")
    save(folder, "profile-update-trial.json", {**result, "checked_at": int(time.time())})
    print("Проверка на VPS пройдена. История, память и авторизация проверены после отката.")


def maintenance(conn, folder, hostname, operation):
    if operation == "audit":
        sources = {"probe.py": SOURCE / "check_server_security.py"}
        cmd = "/usr/bin/python3 -I -B ./probe.py --on-server " + hostname
        result_name = "host-security.json"
    elif operation == "check":
        sources = {"probe.py": SOURCE / "probe_studio.py"}
        cmd = "/usr/bin/python3 -I -B ./probe.py " + hostname
        result_name = "preflight.json"
    else:
        package = folder / "payload.tar.gz"
        if hashlib.sha256(package.read_bytes()).hexdigest() != DIGEST:
            stop("Контрольная сумма установщика отличается")
        sources = {
            "payload.tar.gz": package,
            "probe_studio.py": SOURCE / "probe_studio.py",
            "start_checked_service.sh": SOURCE / "start_checked_service.sh",
        }
        cmd = "/bin/sh ./start_checked_service.sh " + hostname + " " + DIGEST
        result_name = "deployment.json"
    with staging(conn) as stage:
        for filename, path in sources.items():
            with path.open("rb") as source:
                remote(conn, "umask 077 && cat > " + stage + "/" + filename, stdin=source)
        privileged = (
            "set -eu; umask 077; temp=$(mktemp -d /tmp/satori-admin-root.XXXXXXXX); "
            'trap \'rm -rf -- "$temp"\' EXIT; cd "$temp"; '
            + " ".join("cp -- " + stage + "/" + k + " ./;" for k in sources)
            + " "
            + cmd
        )
        command = sudo("/bin/sh -c " + shlex.quote(privileged))
        remote(conn, "umask 077; " + command + " > " + stage + "/out.json", interactive=True)
        result = json.loads(
            remote(conn, "cat " + stage + "/out.json", stdout=subprocess.PIPE).stdout
        )
    if operation == "audit" and ("checked_at" not in result or "local_listeners" not in result):
        stop("Сервер не подтвердил аудит")
    if operation == "check" and not isinstance(result.get("all_trial_checks_passed"), bool):
        stop("Сервер не вернул оценку ресурсов")
    if operation == "install" and (
        result.get("bundle_sha256") != DIGEST
        or result.get("local_pinned_https_control_ready") is not True
    ):
        stop("Сервер не подтвердил состояние службы")
    save(folder, result_name, result)
    return result


def seal(address, hostname, folder):
    if not (folder / "ssh-admin-verified.json").is_file():
        stop("Сначала запусти enroll и проверь новый вход")
    print(
        "Закрытие прямого root остановит внешние SSH-задачи, если они ещё используют root. "
        "Продолжай после проверки аварийной консоли EDIS, резервных кодов и переноса таких задач."
    )
    if input("Для переключения введи ЗАКРЫТЬ ROOT: ").strip() != "ЗАКРЫТЬ ROOT":
        stop("Переключение отменено")
    key_only_denied(address, ADMIN)
    with session(address, ADMIN) as conn:
        verify_admin(conn)
        remote(conn, sudo(server_code("seal", hostname)), interactive=True)
        # Keep the proven admin connection until a fresh connection has also worked.
        with session(address, ADMIN) as fresh:
            verify_admin(fresh)
            report = maintenance(fresh, folder, hostname, "audit")
            verify_report(report)
        key_only_denied(address, "root")
        if (report.get("ssh_root_from_this_connection") or {}).get("permitrootlogin") != "no":
            stop("Аудит не подтвердил отключение прямого входа root")
        remote(conn, sudo(server_code("confirm", hostname)), interactive=True)
        save(
            folder,
            "ssh-cutover.json",
            {
                "hostname": hostname,
                "verified_at": int(time.time()),
                "root_login_denied": True,
                "admin_fresh_mfa_sudo": True,
            },
        )
        profile = json.loads((folder / "ssh-target.json").read_text())
        profile["user"] = ADMIN
        save(folder, "ssh-target.json", profile)
    print("Прямой SSH-вход root закрыт. Новый вход администратора и sudo проверены.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "operation",
        choices=("enroll", "seal", "audit", "check", "install", "login", "rehearse-update"),
    )
    parser.add_argument("--folder", type=Path, default=DEFAULT_FOLDER)
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        stop("Нужен обычный интерактивный Терминал владельца на Mac")
    os.umask(0o077)
    folder = args.folder.resolve()
    address, hostname = host_profile(folder)
    if args.operation == "enroll":
        enroll(address, hostname, folder)
    elif args.operation == "seal":
        seal(address, hostname, folder)
    else:
        with session(address, ADMIN) as conn:
            if args.operation == "login":
                remote(conn, 'exec "$SHELL" -l', interactive=True)
            elif args.operation == "rehearse-update":
                rehearse_update(conn, folder)
            else:
                maintenance(conn, folder, hostname, args.operation)
                print("Проверка завершена, отчёт сохранён в проекте.")


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        subprocess.SubprocessError,
        EOFError,
    ) as exc:
        sys.exit(
            str(exc)
            if isinstance(exc, RuntimeError)
            else "Операция не завершена: " + type(exc).__name__
        )
