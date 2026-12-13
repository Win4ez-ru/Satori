# ruff: noqa: RUF001 - Russian operator prompts.
"""Set up the Satori iPhone's private route over the owner's existing admin SSH flow."""

import argparse
import base64
import binascii
import ipaddress
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "docs/assistant-2026-11-27/deploy"))
import admin_ssh as admin  # noqa: E402


def public_key(value: str) -> str:
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raw = b""
    if len(raw) != 32 or not any(raw) or base64.b64encode(raw).decode() != value:
        raise ValueError("Нужен публичный ключ интерфейса iPhone из WireGuard.")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--status", action="store_true", help="Показать последнее рукопожатие")
    modes.add_argument("--diagnose", action="store_true", help="Проверить одну попытку с iPhone")
    args = parser.parse_args()
    address, hostname = admin.host_profile(admin.DEFAULT_FOLDER)
    address = str(ipaddress.IPv4Address(address))
    if not sys.stdin.isatty():
        raise ValueError("Запусти эту команду в Терминале на Mac.")
    peer = ""
    if not (args.status or args.diagnose):
        print("В WireGuard на iPhone создай туннель с нуля и нажми «Сгенерировать ключи».")
        peer = public_key(input("Вставь публичный ключ iPhone (Public key): ").strip())
    script = (HERE / "phone_vpn_server.sh").read_text()
    command = shlex.join(
        ["sudo", "-k", "--", "/bin/bash", "-c", script, "satori-phone", hostname, address, peer]
        + (["diagnose"] if args.diagnose else [])
    )
    with admin.session(address, admin.ADMIN) as conn:
        admin.remote(conn, command, interactive=True)


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt, ValueError) as error:
        sys.exit(str(error) or "Остановлено.")
