# ruff: noqa: RUF001 - Russian operator prompts.
"""Owner-launched enrollment and restart verification over the existing admin MFA connection."""

import argparse
import getpass
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OP = ROOT / "docs/assistant-2026-11-27/deploy"
ART = ROOT / "var/artifacts/daily-assistant-20261118"
sys.path[:0] = [str(OP), str(ROOT / "src")]
import admin_ssh as admin  # noqa: E402

from satori.desktop.settings import load_preferences  # noqa: E402
from satori.infrastructure.gmail.contracts import GmailError  # noqa: E402
from satori.infrastructure.gmail.oauth import OAuthLoopback, load_configuration  # noqa: E402

WHEEL = "tdjson-1.8.67-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"
URL = (
    "https://files.pythonhosted.org/packages/b0/8c/4910cb619990c717294993ae20a688303dada3913cf1f1912ee7d837e515/"
    + WHEEL
)
FILES = (
    "core-base.sha256",
    "core-added.txt",
    "core-overlay.sha256",
    "core-layouts.sha256",
    "stage_core.py",
    "phone.py",
    "accounts.py",
    "telegram_source.py",
    "source_service.py",
    "relay.py",
    "install.sh",
    "satori-source-trial.service",
    "satori-source-trial.socket",
)
REMOTE = "/opt/satori-source-trial/current/relay.py"


class UserError(ValueError):
    pass


def rpc(conn, op, **fields):
    wire = json.dumps({"op": op, **fields}).encode() + b"\n"
    try:
        result = admin.remote(
            conn,
            "/usr/bin/python3 -I -B " + REMOTE,
            renew_session=True,
            input=wire,
            stdout=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 255:
            raise
        raise UserError(
            "Не удалось подтвердить результат команды по SSH. "
            "Запусти мастер повторно для сверки состояния на VPS. "
            "Если SSH попросит Verification code, введи свежий код входа на VPS."
        ) from None
    data = json.loads(result.stdout)
    if "error" in data:
        raise UserError(data["error"])
    return data


def reviewed_overlay():
    base = (HERE / "core-base.sha256").read_text().splitlines()
    names = [line.partition("  ")[2] for line in base]
    names.extend((HERE / "core-added.txt").read_text().splitlines())
    pins = (HERE / "core-overlay.sha256").read_text().splitlines()
    if not names or len(names) != len(set(names)) or len(pins) != len(names):
        raise UserError("Некорректный список файлов сервера")
    for name, pin in zip(names, pins, strict=True):
        expected, _, pinned_name = pin.partition("  ")
        if name != pinned_name or not re.fullmatch(r"src/satori/(?:\w+/)*\w+\.py", name):
            raise UserError("Некорректный список файлов сервера")
        path = ROOT / name
        if path.resolve() != path or not path.is_file():
            raise UserError("Не найден исходный файл сервера")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise UserError("SHA-256 исходного файла сервера не совпадает")
        yield name, data


def archive():
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:

        def add(name, data):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))

        for name in FILES:
            add(name, (HERE / name).read_bytes())
        for name, data in reviewed_overlay():
            add("overlay/" + name, data)
    return stream.getvalue()


def install(conn, hostname):
    payload = archive()
    digest = hashlib.sha256(payload).hexdigest()
    current = admin.remote(conn, "hostname", stdout=subprocess.PIPE, text=True).stdout.strip()
    if current != hostname:
        raise UserError("Идентификатор сервера отличается от профиля AI Studio")
    exists = (
        subprocess.run(
            [*conn[0], "-T", "-o", "BatchMode=yes", conn[1], "test -f " + REMOTE]
        ).returncode
        == 0
    )
    if exists:
        try:
            if rpc(conn, "ping").get("release") == digest:
                return
        except (UserError, subprocess.CalledProcessError):
            pass
    print(
        "Устанавливаю отдельную тестовую службу. Для этого Терминал запросит пароль sudo.",
        flush=True,
    )
    with admin.staging(conn) as stage:
        admin.remote(conn, "umask 077 && cat > " + stage + "/sources.tar", input=payload)
        admin.remote(
            conn,
            "cd "
            + stage
            + " && umask 077 && curl -fsSL --proto '=https' --max-time 150 "
            + shlex.quote(URL)
            + " -o "
            + WHEEL,
        )
        script = (
            "set -eu; umask 077; t=$(mktemp -d /tmp/satori-source-root.XXXXXXXX); "
            'trap \'rm -rf -- "$t"\' EXIT; cd "$t"; cp -- ' + stage + "/sources.tar ./; "
            "cp -- " + stage + "/" + WHEEL + " ./; "
            "printf '%s  sources.tar\\n' " + digest + " | sha256sum -c - >/dev/null; "
            "tar -xf sources.tar; /bin/sh ./install.sh " + digest
        )
        admin.remote(conn, "sudo -k -- /bin/sh -c " + shlex.quote(script), interactive=True)
    if rpc(conn, "ping").get("release") != digest:
        raise UserError("Сервер не подтвердил версию")


def ask(text):
    while True:
        answer = input(text + " [да/нет] ").strip().casefold()
        if answer in {"да", "д", "yes", "y"}:
            return True
        if answer in {"нет", "н", "no", "n"}:
            return False
        print("Введи «да» или «нет».")


def gmail_client():
    saved = load_preferences().gmail_client_configuration_path
    if saved is not None:
        try:
            config = load_configuration(saved)
        except GmailError:
            pass
        else:
            print("Использую OAuth-клиент, который ты уже выбрал в Сатори на Mac.")
            return config
    print(
        "Выбери скачанный JSON. Чтобы получить его, войди под этим тестовым Gmail на "
        "https://console.cloud.google.com/auth/overview/personal и выбери Desktop app → Continue → "
        "Download JSON. В проекте включи Gmail API: "
        "https://console.cloud.google.com/apis/library/gmail.googleapis.com"
    )
    selected = subprocess.run(
        [
            "/usr/bin/osascript",
            "-e",
            'POSIX path of (choose file with prompt "OAuth JSON для тестовой почты Сатори")',
        ],
        capture_output=True,
        text=True,
    )
    if selected.returncode:
        raise UserError("Выбор OAuth-клиента отменён")
    return load_configuration(Path(selected.stdout.strip()))


def enroll_gmail(conn):
    expected = input("Адрес тестового Gmail, который разрешаешь подключить: ").strip()
    if not expected or "@" not in expected:
        raise UserError("Нужен адрес тестового Gmail")
    login = OAuthLoopback(gmail_client())
    try:
        url = urlsplit(login.authorization_url)
        params = dict(parse_qsl(url.query))
        params.update(access_type="offline", prompt="consent select_account", login_hint=expected)
        url = urlunsplit(url._replace(query=urlencode(params)))
        if not webbrowser.open(url):
            print("Открой в браузере на этом Mac:", url)
        code = login.wait(threading.Event())
        result = rpc(conn, "gmail-enroll", form=login.token_form(code), expected_account=expected)
        print("Gmail подключён:", result["account"])
    finally:
        login.close()


def enroll_tg(conn, configured):
    if configured:
        state = rpc(conn, "tg-state")
    else:
        print("Введи реквизиты своего приложения с my.telegram.org для отдельного тестового входа.")
        api_id = int(getpass.getpass("Telegram API ID: "))
        api_hash = getpass.getpass("Telegram API hash: ").strip()
        state = rpc(conn, "tg-enroll", api_id=api_id, api_hash=api_hash)
    for _ in range(6):
        if state.get("state") == "ready":
            return state
        field = state["state"]
        prompt = {
            "phone": "Номер тестового аккаунта (+…): ",
            "code": "Код входа от Telegram: ",
            "password": "Пароль Telegram 2FA: ",
        }[field]
        state = rpc(conn, "tg-login", field=field, value=getpass.getpass(prompt))
    raise UserError("Telegram не завершил вход")


def select_peer(conn):
    while True:
        entry = input(
            "Введи @username или ссылку t.me из профиля собеседника. "
            "Enter покажет недавние личные диалоги: "
        ).strip()
        direct = re.fullmatch(r"(?:@|(?:https?://)?t\.me/)([A-Za-z][A-Za-z0-9_]{3,31})/?", entry)
        if direct:
            handle = label = "@" + direct[1]
        else:
            if entry.startswith(("@", "http", "t.me/")):
                print("Нужен @username или ссылка вида https://t.me/username из профиля.")
                continue
            choices = rpc(conn, "tg-chats")["choices"]
            if entry:
                choices = [c for c in choices if entry.casefold() in c["title"].casefold()]
            if not choices:
                print(
                    "Среди недавних личных чатов совпадений нет. "
                    "Скопируй ссылку из профиля нужного собеседника в Telegram."
                )
                if not ask("Выбрать другим способом?"):
                    return False
                continue
            for i, choice in enumerate(choices, 1):
                print(i, choice["title"])
            while True:
                raw = input("Номер диалога (Enter — вернуться к поиску): ").strip()
                if not raw:
                    break
                if (
                    raw.isascii()
                    and raw.isdigit()
                    and len(raw) <= 2
                    and 1 <= int(raw) <= len(choices)
                ):
                    selected = choices[int(raw) - 1]
                    break
                print("Укажи номер из списка.")
            if not raw:
                continue
            handle, label = selected["id"], selected["title"]
        if not ask(f"Выбрать «{label}» для проверки до 32 последних сообщений за неделю?"):
            return False
        try:
            rpc(conn, "tg-select", handle=handle)
        except UserError as err:
            if str(err) not in {
                "telegram_searchPublicChat_400",
                "telegram_searchPublicChat_404",
                "telegram_private_peer_required",
                "telegram_getChat_400",
            }:
                raise
            if str(err) == "telegram_private_peer_required":
                print(
                    "Это не доступный личный чат с другим человеком. "
                    "Группа, канал, бот и собственный аккаунт сюда не подходят."
                )
            else:
                print(
                    "Telegram не смог открыть этот диалог. Проверь ссылку в профиле собеседника "
                    "или выбери диалог из списка."
                )
            continue
        print("Диалог выбран.")
        return True


def pair_phone(control, *, imported=False):
    def current_device():
        try:
            return control("device")
        except UserError as exc:
            if exc.args != ("phone_pairing_required",):
                raise
            return None

    device = current_device()
    if device is not None:
        return device
    if imported:
        input("Оставь адрес и SHA256 из профиля. Нажми Enter здесь, чтобы получить код: ")
    else:
        input(
            "На iPhone открой Сатори → Настройки и вставь адрес и SHA256 из строк выше. "
            "Когда оба поля заполнены, нажми Enter здесь, чтобы получить код: "
        )
    issue_code = True
    while (device := current_device()) is None:
        if issue_code:
            pair = control("pair-meeting")
            print("Код привязки тестового iPhone (действует 2 минуты):", pair["code"])
            print("Введи его в поле «Одноразовый код» на iPhone и нажми «Подключиться».")
        else:
            print("Сервер пока не подтвердил привязку iPhone.")
        answer = input(
            "Когда появится «Проверить соединение», нажми Enter здесь. "
            "Если нужен новый код, введи «код» и нажми Enter: "
        )
        issue_code = answer.strip().casefold() == "код"
    return device


def phone_trial(conn, status, *, imported=False):
    def control(operation, **fields):
        return rpc(conn, "phone-command", command={"operation": operation, **fields})

    if not status["phone_configured"]:
        print("Для iPhone нужен приватный IP этого VPS, доступный телефону через VPN.")
        bind = (
            input("Приватный IP VPS (Enter для проверки только на сервере): ").strip()
            or "127.0.0.1"
        )
        user = input("Apple ID отдельного тестового календаря: ").strip()
        password = getpass.getpass("Пароль приложения Apple для тестового iCloud: ")
        rpc(conn, "phone-setup", bind=bind, user=user, password=password)
    endpoint = control("endpoint")
    print("Адрес в приложении Сатори:", endpoint["endpoint"])
    print("Отпечаток сертификата:", endpoint["sha256"])
    device = pair_phone(control, imported=imported)
    print("VPS подтвердил привязку iPhone. Загружаю беседы Сатори.")
    sessions = control("sessions")["sessions"]
    if not sessions:
        raise UserError("В профиле Сатори нет доступных бесед")
    if len(sessions) != 1:
        for i, s in enumerate(sessions, 1):
            print(i, s["session_id"])
        n = int(input("Номер беседы для доступа: "))
        if not 1 <= n <= len(sessions):
            raise UserError("Неверная беседа")
    else:
        n = 1
    print("Читаю список календарей iCloud.")
    catalog = control("calendar-catalog")
    for row in catalog["calendars"]:
        print(row["index"], "".join(c for c in row["title"] if c.isprintable()))
    available = {row["index"] for row in catalog["calendars"]}
    if not available:
        raise UserError("В учётной записи нет доступных календарей")
    while True:
        raw = input("Номера календарей для проверки занятости, через запятую: ")
        try:
            indices = list(dict.fromkeys(int(part.strip()) for part in raw.split(",")))
        except ValueError:
            indices = []
        if 1 <= len(indices) <= 32 and set(indices) <= available:
            break
        print("Выбери от 1 до 32 календарей по номерам из списка.")
    if ask("Разрешить этому iPhone на час сверять выбранный Telegram-чат с этими календарями?"):
        write = ask("Разрешить серверу создавать встречи по твоему «добавь», если время свободно?")
        target = {}
        if write:
            index = indices[0]
            if len(indices) > 1:
                while True:
                    choice = input("Номер одного выбранного календаря для новых встреч: ").strip()
                    if choice in {str(i) for i in indices}:
                        index = int(choice)
                        break
                    print("Укажи номер из календарей, выбранных для проверки занятости.")
            target["create_target_index"] = index
        control(
            "calendar-enable",
            catalog_id=catalog["catalog_id"],
            device_id=device["deviceID"],
            session_id=sessions[n - 1]["session_id"],
            indices=indices,
            minutes=60,
            with_meeting=True,
            allow_meeting_create=write,
            **target,
        )
        print(
            "Выключи Mac и открой выбранную беседу на iPhone. Напиши «Проверь встречу из Telegram»."
        )


def check_meeting(conn, interactive, *, by_name=False):
    recoverable = {
        "telegram_selected_peer_unavailable",
        "telegram_createPrivateChat_400",
        "telegram_selected_peer_not_in_recent",
        "telegram_selected_peer_not_in_search",
        "telegram_searchPublicChat_400",
        "telegram_peer_changed",
    }
    try:
        return rpc(conn, "tg-meeting")
    except UserError as err:
        if not interactive or str(err) not in recoverable:
            raise
    print("Telegram сохранил вход. Нужно снова найти ранее выбранный диалог по тому же ID.")
    prompt = (
        "Введи имя собеседника как в Telegram или его @username"
        if by_name
        else "Введи @username собеседника"
    )
    for attempt in range(3):
        hint = input(prompt + ", либо Enter для сверки ID в 20 недавних чатах: ").strip()
        try:
            rpc(conn, "tg-recover", handle=hint)
            return rpc(conn, "tg-meeting")
        except UserError as err:
            if attempt == 2 or str(err) not in recoverable:
                raise
            details = {
                "telegram_peer_changed": "Telegram вернул другой ID. Прежний диалог сохранён.",
                "telegram_searchPublicChat_400": "Telegram не смог открыть этот @username.",
                "telegram_selected_peer_not_in_recent": "Прежнего ID нет среди 20 недавних чатов.",
                "telegram_selected_peer_not_in_search": "В совпадениях по имени нет прежнего ID.",
            }
            print(details.get(str(err), "Не удалось сопоставить прежний диалог."))


def show_meeting(found):
    if "day" in found:
        labels = {
            "confirmed": "Встреча согласована",
            "proposed_move": "В чате предложен перенос",
            "confirmed_move": "Перенос согласован",
            "proposed_cancel": "В чате предложена отмена",
            "cancelled": "Встреча отменена",
            "unchanged": "Сохранилось прежнее время встречи",
            "unclear": "Итог обсуждения неоднозначен",
        }
        print(labels[found["meeting"]], "·", found["day"], found["time"], "МСК")
        return "read_with_result"
    print(
        "Диалог прочитан. Среди проверенных сообщений за неделю "
        "подтверждённая встреча не найдена (проверяется до 32 сообщений)."
    )
    return "read_without_confirmation"


def run(conn, mode, folder):
    status = rpc(conn, "ping")
    if mode in ("recover-chat", "select-chat", "phone"):
        if not status["telegram_configured"]:
            raise UserError("На сервере нет подключённого тестового Telegram")
        if mode == "select-chat" and not select_peer(conn):
            print("Выбор оставлен без изменений.")
            return
        receipt = {"release": status["release"], "checked_at": int(time.time())}
        try:
            receipt["telegram_meeting_check"] = show_meeting(
                check_meeting(
                    conn,
                    mode != "select-chat",
                    by_name=status.get("telegram_lookup_by_name", False),
                )
            )
        except UserError as err:
            receipt.update(telegram_meeting_check="failed", telegram_meeting_error=str(err))
            raise
        finally:
            admin.save(folder, "telegram-read-trial.json", receipt)
        if mode == "phone" or (
            mode == "select-chat" and ask("Перейти к настройке календаря iPhone сейчас?")
        ):
            return phone_trial(conn, status)
        return
    gmail_result = "not_connected"
    gmail_error = None
    if mode == "disconnect":
        if status.get("phone_configured") and ask(
            "Отозвать тестовый iPhone и забыть данные iCloud?"
        ):
            rpc(conn, "phone-forget")
        for provider, op in (("Gmail", "gmail-disconnect"), ("Telegram", "tg-disconnect")):
            if status[provider.lower() + "_configured"] and ask(
                "Отключить тестовый " + provider + "?"
            ):
                print(rpc(conn, op))
        return
    if mode == "connect":
        if not status["gmail_configured"] and ask("Подключить тестовый Gmail?"):
            try:
                enroll_gmail(conn)
            except GmailError as err:
                gmail_result, gmail_error = "enrollment_failed", err.code
                print("Google не завершил вход:", err.code)
                if err.code in {"login_denied", "timeout"}:
                    print("Проверь, разрешён ли вход с тестовым адресом в этом проекте Google.")
            except UserError as err:
                gmail_result, gmail_error = "enrollment_failed", str(err)
                print("Gmail:", err)
        elif not status["gmail_configured"]:
            gmail_result = "skipped"
        if status["telegram_configured"] or ask("Подключить тестовый Telegram?"):
            state = enroll_tg(conn, status["telegram_configured"])
            if not state["selected"] or ask("Сменить выбранный тестовый чат?"):
                select_peer(conn)
    before = rpc(conn, "ping")
    if not (before["gmail_configured"] or before["telegram_configured"]):
        print("Тестовые аккаунты пока не подключены.")
        return

    def identities():
        mail = rpc(conn, "gmail-check")["account"] if before["gmail_configured"] else None
        tg = rpc(conn, "tg-state") if before["telegram_configured"] else None
        if tg and tg["state"] != "ready":
            raise UserError("Тестовый Telegram ещё не авторизован")
        return mail, tg

    first = identities()
    rpc(conn, "restart-trial")
    after = rpc(conn, "ping")
    if before["pid"] == after["pid"] or first != identities():
        raise UserError("Повторный запуск не подтвердил те же аккаунты")
    receipt = {
        "checked_at": int(time.time()),
        "release": after["release"],
        "different_process": True,
        "gmail_restored": first[0] is not None,
        "telegram_restored": first[1] is not None,
        "selected_chat_restored": bool(first[1] and first[1]["selected"]),
        "gmail_status": "verified" if first[0] is not None else gmail_result,
        "gmail_error": gmail_error,
        "telegram_meeting_check": "pending"
        if first[1] and first[1]["selected"]
        else "not_selected",
    }
    admin.save(folder, "source-account-trial.json", receipt)
    print(
        "Gmail:",
        {
            "verified": "вход сохранился после перезапуска",
            "skipped": "пропущен",
            "not_connected": "пока не подключён",
            "enrollment_failed": "подключение не завершилось",
        }[receipt["gmail_status"]],
    )
    print("Telegram:", "вход сохранился после перезапуска" if first[1] else "не подключён")
    if receipt["selected_chat_restored"]:
        try:
            found = check_meeting(
                conn,
                mode == "connect" or sys.stdin.isatty(),
                by_name=status.get("telegram_lookup_by_name", False),
            )
        except UserError as err:
            receipt.update(telegram_meeting_check="failed", telegram_meeting_error=str(err))
            admin.save(folder, "source-account-trial.json", receipt)
            raise UserError("Проверка выбранного диалога остановилась. Код: " + str(err)) from None
        receipt["telegram_meeting_check"] = show_meeting(found)
        admin.save(folder, "source-account-trial.json", receipt)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "mode",
        nargs="?",
        default="connect",
        choices=["connect", "check", "disconnect", "phone", "recover-chat", "select-chat"],
    )
    options = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise UserError("Нужен Терминал владельца")
    os.umask(0o077)
    folder = ART / "studio-server-20261127"
    address, hostname = admin.host_profile(folder)
    with admin.session(address, admin.ADMIN) as conn:
        if options.mode in ("recover-chat", "select-chat"):
            actual = admin.remote(
                conn, "hostname", stdout=subprocess.PIPE, text=True
            ).stdout.strip()
            if actual != hostname:
                raise UserError("Идентификатор сервера отличается от профиля AI Studio")
        else:
            install(conn, hostname)
        run(conn, options.mode, folder)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("Операция остановлена владельцем")
    except UserError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit("Проверка остановлена (" + type(exc).__name__ + ")")
