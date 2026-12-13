"""Ubuntu 24.04 part of the interactive, owner-operated SSH enrollment."""

import fcntl
import hashlib
import os
import pwd
import re
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ADMIN = "satori-admin"
HOME_DIR = Path("/home") / ADMIN
STATE = Path("/var/lib/satori-ssh-enrollment")
SSHD = Path("/etc/ssh/sshd_config")
PAM = Path("/etc/pam.d/sshd")
ADMIN_BLOCK = """
# Satori named administrator
Match User satori-admin
    AuthenticationMethods publickey,keyboard-interactive:pam
    KbdInteractiveAuthentication yes
    PubkeyAuthentication yes
    PasswordAuthentication no
"""
ROOT_BLOCK = """
# Satori confirmed cutover
Match User root
    PermitRootLogin no
"""
AUTH = "@include common-auth"
AUTH_BLOCK = """# Satori named administrator: other accounts keep the original stack
auth [success=1 default=ignore] pam_succeed_if.so quiet user != satori-admin
auth [success=done default=die] pam_google_authenticator.so
@include common-auth"""
TIMER = "satori-ssh-cutover-rollback"


def fail(message):
    raise RuntimeError(message)


def run(*argv, **opts):
    return subprocess.run(argv, check=True, **opts)


def contents(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        fail("Неожиданные права системного файла " + str(path))
    return path.read_bytes()


def replace(path, old, new):
    if contents(path) != old:
        fail("Конфигурация изменилась во время настройки")
    info = path.stat()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            os.fchown(tmp.fileno(), info.st_uid, info.st_gid)
            os.fchmod(tmp.fileno(), stat.S_IMODE(info.st_mode))
            tmp.write(new)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def cutover():
    current = contents(SSHD)
    if ROOT_BLOCK.encode() in current:
        validate(True)
        return
    if effective("root").get("permitrootlogin") == "no":
        fail("Прямой root уже отключён другой конфигурацией")
    pending = STATE / "rollback-pending"
    if pending.exists():
        fail("Предыдущее переключение ещё ожидает проверки или автоматического возврата")
    # The timer survives a dropped terminal and only restores the exact trial change.
    # Store no keys, OTP seeds or credentials with the recovery program.
    wanted = (current.decode().rstrip("\n") + "\n" + ROOT_BLOCK).encode()
    (STATE / "before-root").write_bytes(current)
    pending.write_text(hashlib.sha256(wanted).hexdigest())
    program = """import fcntl, hashlib, os, pathlib, shutil, subprocess, tempfile
base=pathlib.Path('/var/lib/satori-ssh-enrollment')
with (base/'lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    pending=base/'rollback-pending'
    if pending.exists():
        path=pathlib.Path('/etc/ssh/sshd_config')
        if hashlib.sha256(path.read_bytes()).hexdigest()==pending.read_text():
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
                f.write((base/'before-root').read_bytes())
                f.flush()
                os.fsync(f.fileno())
                shutil.copymode(path, f.name)
                os.chown(f.name, path.stat().st_uid, path.stat().st_gid)
                os.replace(f.name,path)
            subprocess.run(['/usr/sbin/sshd','-t'],check=True)
            subprocess.run(['systemctl','reload','ssh.service'],check=True)
        pending.unlink()
"""
    recovery = STATE / "rollback.py"
    recovery.write_text(program)
    try:
        run(
            "systemd-run",
            "--unit=" + TIMER,
            "--on-active=15m",
            "--timer-property=AccuracySec=1s",
            "--collect",
            "/usr/bin/python3",
            "-I",
            "-B",
            str(recovery),
        )
        run("systemctl", "is-active", "--quiet", TIMER + ".timer")
        set_policy(seal=True)
    except BaseException:
        # A running timer is safe even if no change was applied.
        if contents(SSHD) == current:
            pending.unlink(missing_ok=True)
        raise


def pam_config(original):
    if original.count(AUTH_BLOCK) == 1:
        original = original.replace(AUTH_BLOCK, AUTH, 1)
    lines = [
        x.strip() for x in original.splitlines() if x.strip() and not x.lstrip().startswith("#")
    ]
    if (
        [x for x in lines if x.startswith(("auth ", "auth\t", "-auth"))]
        or [
            x
            for x in lines
            if x.startswith("@include")
            and x
            not in (
                "@include common-account",
                "@include common-password",
                "@include common-session",
            )
        ]
        != [AUTH]
        or len(re.findall(r"^@include common-auth$", original, re.MULTILINE)) != 1
    ):
        fail("Нестандартный PAM. Конфигурация оставлена для ручной проверки.")
    return re.sub(r"^@include common-auth$", AUTH_BLOCK, original, flags=re.MULTILINE)


def effective(user):
    peer, _, server, port = os.environ["SSH_CONNECTION"].split()
    context = f"user={user},addr={peer},host={peer},laddr={server},lport={port}"
    result = run("/usr/sbin/sshd", "-T", "-C", context, capture_output=True, text=True)
    return {
        key.lower(): value
        for key, value in (
            line.split(maxsplit=1) for line in result.stdout.splitlines() if " " in line
        )
    }


def validate(seal):
    run("/usr/sbin/sshd", "-t")
    config = effective(ADMIN)
    expected = {
        "usepam": "yes",
        "pubkeyauthentication": "yes",
        "passwordauthentication": "no",
        "kbdinteractiveauthentication": "yes",
        "authenticationmethods": "publickey,keyboard-interactive:pam",
    }
    if any(config.get(k) != v for k, v in expected.items()) or (
        seal and effective("root").get("permitrootlogin") != "no"
    ):
        fail("Параметры sshd отличаются от ожидаемых")


def set_policy(seal=False):
    changes = []
    root_before = effective("root")
    try:
        for path, block in ((PAM, None), (SSHD, ROOT_BLOCK if seal else ADMIN_BLOCK)):
            old = contents(path)
            text = old.decode()
            new = (
                pam_config(text)
                if block is None
                else text
                if block in text
                else text.rstrip("\n") + "\n" + block
            ).encode()
            if old != new:
                backup = STATE / (
                    path.name
                    + ("-pam" if path == PAM else "-ssh")
                    + (".pre-cutover" if seal else ".pre-enroll")
                )
                if not backup.exists():
                    with backup.open("xb") as f:
                        f.write(old)
                replace(path, old, new)
                changes.append((path, old, new))
        validate(seal)
        if not seal and effective("root") != root_before:
            fail("Пробная настройка неожиданно изменила рабочий вход root")
        if changes:
            run("systemctl", "reload", "ssh.service")
    except BaseException:
        for path, old, new in reversed(changes):
            replace(path, new, old)
        if changes:
            run("/usr/sbin/sshd", "-t")
            run("systemctl", "reload", "ssh.service")
        raise


def account(pub):
    marker = STATE / "account"
    try:
        user = pwd.getpwnam(ADMIN)
    except KeyError:
        if marker.exists() or HOME_DIR.exists() or HOME_DIR.is_symlink():
            fail("Обнаружены остатки чужой учётной записи")
        run("useradd", "--create-home", "--user-group", "--shell", "/usr/sbin/nologin", ADMIN)
        user = pwd.getpwnam(ADMIN)
        marker.write_text(str(user.pw_uid) + "\n" + pub)
    if (
        not marker.exists()
        or contents(marker).decode() != str(user.pw_uid) + "\n" + pub
        or user.pw_uid == 0
        or user.pw_dir != str(HOME_DIR)
    ):
        fail("Существующую учётную запись автоматически изменять нельзя")
    return user


def enroll(pub):
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]{40,160}", pub):
        fail("Ожидался открытый ключ Ed25519")
    if not Path("/usr/bin/google-authenticator").exists():
        run(
            "apt-get",
            "install",
            "--no-remove",
            "--no-install-recommends",
            "-y",
            "libpam-google-authenticator",
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "l"},
        )
    if not list(Path("/usr/lib").glob("*/security/pam_google_authenticator.so")):
        fail("Модуль одноразовых кодов не найден")
    user = account(pub)
    seed = HOME_DIR / ".google_authenticator"
    if not seed.exists():
        print(
            "Отсканируй QR в этом окне аутентификатором на iPhone. "
            "Резервные коды запиши отдельно. Ссылку для QR в браузере не открывай.",
            flush=True,
        )
        run(
            "runuser",
            "-u",
            ADMIN,
            "--",
            "google-authenticator",
            "-t",
            "-d",
            "-f",
            "-r",
            "3",
            "-R",
            "30",
            "-w",
            "3",
            "-Q",
            "utf8",
            "-i",
            "Satori SSH",
            "-l",
            ADMIN,
        )
    info = seed.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != user.pw_uid or info.st_mode & 0o077:
        fail("Проверь владельца и права файла аутентификатора")
    status = run("passwd", "-S", ADMIN, text=True, capture_output=True).stdout.split()
    set_policy()
    if status[1] != "P":
        print(
            "Задай пароль нового администратора для sudo. При вводе символов не видно.", flush=True
        )
        run("passwd", ADMIN)
    # All files under the new home are written as the new account, never as root.
    key_script = """set -eu
umask 077
cd "$HOME"
test ! -L .ssh
mkdir -p .ssh
test ! -L .ssh/authorized_keys
if test -e .ssh/authorized_keys; then
    test "$(cat .ssh/authorized_keys)" = "$1"
else
    printf '%s\n' "$1" > .ssh/authorized_keys
fi"""
    run("runuser", "-u", ADMIN, "--", "/bin/sh", "-c", key_script, "key", pub, cwd="/")
    run("usermod", "-aG", "sudo", "-s", "/bin/bash", ADMIN)
    run("visudo", "-c", stdout=subprocess.DEVNULL)


def main():
    operation, host, *args = sys.argv[1:]
    studio = Path("/etc/ai-studio/edis-live").exists() or Path("/opt/ai-studio/releases").is_dir()
    if os.geteuid() != 0 or socket.gethostname() != host or not studio:
        fail("Нужен администратор выбранного VPS AI Studio")
    os.umask(0o077)
    STATE.mkdir(mode=0o700, exist_ok=True)
    info = STATE.lstat()
    if info.st_uid != 0 or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
        fail("Неожиданные права служебного каталога")
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if operation == "enroll" and len(args) == 1:
            enroll(args[0])
        elif operation == "seal" and not args:
            if not (STATE / "account").is_file() or AUTH_BLOCK not in contents(PAM).decode():
                fail("Сначала заверши настройку именного администратора")
            validate(False)
            cutover()
        elif operation == "confirm" and not args:
            validate(True)
            pending = STATE / "rollback-pending"
            if pending.exists():
                if hashlib.sha256(contents(SSHD)).hexdigest() != pending.read_text():
                    fail("Конфигурация была изменена во время проверки")
                pending.unlink()
                run("systemctl", "stop", TIMER + ".timer")
        else:
            fail("Неизвестная операция")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(
            str(exc)
            if isinstance(exc, RuntimeError)
            else "Операция не завершена: " + type(exc).__name__
        )
