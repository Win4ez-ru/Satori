#!/bin/sh
# Run inside the owner's temporary upload directory, on the identified AI Studio host.
set -eu
umask 077
expected_host=$1
bundle_digest=$2
test "$(id -u)" = 0
test "$(stat -c '%a:%u' .)" = 700:0
printf '%s  %s\n' "$bundle_digest" payload.tar.gz | sha256sum -c - >&2
python3 -I -B probe_studio.py "$expected_host" > before.json
python3 -I -B -c 'import json,sys; s=json.load(open("before.json")); sys.exit(0 if s.get("all_trial_checks_passed") is True else "Проверка ресурсов на сервере отклонила запуск.")'

ctl=/opt/satori-mobile/satori_service.py
profile=/var/lib/satori-mobile/profile
owner_stamp=/opt/satori-mobile/.studio-deployment
if test -L "$ctl" || test -e /opt/satori-mobile/releases/pending.json; then
    echo 'Служба уже перешла на управление версиями. Используйте процедуру обновления или отката.' >&2
    exit 1
fi
fresh=no
if test ! -e /opt/satori-mobile && test ! -L /opt/satori-mobile && test ! -e /var/lib/satori-mobile && test ! -L /var/lib/satori-mobile; then
    fresh=yes
fi
if test "$fresh" != yes && { test ! -d "$profile" || test -L "$profile" || test ! -f "$profile/satori.db"; }; then
    echo 'У существующей установки отсутствует прежний профиль. Остановлено до запуска службы.' >&2
    exit 1
fi
bundle_install() {
    tar -xzf payload.tar.gz
    sh ./satori-mobile/install.sh >&2
}
if test -e "$owner_stamp"; then
    test -f "$owner_stamp" && test ! -L "$owner_stamp" && test "$(stat -c '%u' "$owner_stamp")" = 0
    test "$(cat "$owner_stamp")" = "$bundle_digest"
    bundle_install
else
    # The bundled installer attests its own existing manifest or refuses foreign paths.
    bundle_install
    printf '%s\n' "$bundle_digest" > "$owner_stamp"
    chmod 0600 "$owner_stamp"
fi
if test "$fresh" = yes; then
    (cd / && runuser -u satori-mobile -- /opt/satori-mobile/venv/bin/python -I -B "$ctl" init-empty) >&2
fi
was_active=no
systemctl is-active --quiet satori-mobile.service && was_active=yes
was_enabled=no
systemctl is-enabled --quiet satori-mobile.service && was_enabled=yes
failed_health() {
    if test "$was_active" = no; then systemctl stop satori-mobile.service; fi
    if test "$was_enabled" = no; then systemctl disable satori-mobile.service; fi
    echo 'Новая служба не прошла проверку, прежнее состояние запуска восстановлено.' >&2
    exit 1
}
systemctl enable --now satori-mobile.service >&2 || failed_health
i=0
until python3 -I -B "$ctl" ctl endpoint > endpoint.json 2>/dev/null; do
    i=$((i+1))
    if test "$i" -ge 30; then failed_health; fi
    sleep 1
done
python3 -I -B - <<'VERIFY_TLS' || failed_health
import hashlib
import hmac
import json
import re
import socket
import ssl
from pathlib import Path

description = json.loads(Path("endpoint.json").read_text())
pin = description["sha256"]
if description["endpoint"] != "https://127.0.0.1:8766" or not re.fullmatch(r"[a-fA-F0-9]{64}", pin):
    raise SystemExit("Локальный адрес или отпечаток службы некорректен")
# The local control socket supplies the pin for this self-signed certificate.
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
context.check_hostname = False
context.verify_mode = ssl.CERT_NONE
with socket.create_connection(("127.0.0.1", 8766), timeout=5) as connection:
    with context.wrap_socket(connection, server_hostname="127.0.0.1") as secure:
        actual = hashlib.sha256(secure.getpeercert(binary_form=True)).hexdigest()
        if not hmac.compare_digest(actual, pin.lower()):
            raise SystemExit("Отпечаток сертификата запущенной службы отличается")
VERIFY_TLS
python3 -I -B probe_studio.py "$expected_host" > after.json || failed_health
python3 -I -B - "$bundle_digest" <<'PY' || failed_health
from pathlib import Path
import subprocess, json, sys
before, after = (json.loads(Path(name).read_text()) for name in ("before.json","after.json"))
if not after["studio_host_confirmed"] or not set(before["studio_units_active"]) <= set(after["studio_units_active"]):
    raise SystemExit("Одна из исходных служб AI Studio больше не активна")
if after["memory_available_min_mib"] < 256:
    raise SystemExit("После старта осталось мало свободной памяти")
fields=("ActiveState", "SubState", "MainPID", "MemoryCurrent", "MemoryMax", "CPUQuotaPerSecUSec")
info=subprocess.check_output(["systemctl","show","satori-mobile.service",*[f"--property={v}" for v in fields]],text=True)
values=dict(x.split("=",1) for x in info.strip().splitlines())
assert values["ActiveState"]=="active" and values["SubState"]=="running" and int(values["MainPID"])>0
assert 0<int(values["MemoryMax"])<=320*1024*1024
print(json.dumps({"service":values,"bundle_sha256":sys.argv[1],"checked_at":after["utc"],
    "studio_units_before":before["studio_units_active"],"studio_units_after":after["studio_units_active"],
    "local_pinned_https_control_ready":True, "calendar_credentials_supplied":False,
    "available_mib_before":before["memory_available_min_mib"],"available_mib_after":after["memory_available_min_mib"]},indent=2))
PY
