#!/bin/sh
set -eu
umask 022
test "$(id -u)" = 0
test "$(uname -sm)" = 'Linux x86_64'
test -d /run/systemd/system
test -x /opt/satori-mobile/venv/bin/python
/usr/bin/python3 -I -B -c 'from cryptography.fernet import Fernet'
getent passwd satori-admin >/dev/null
exec 9>/run/lock/satori-source-trial-install.lock
flock -n 9
base=/opt/satori-source-trial
units=/etc/systemd/system
key=/etc/credstore.encrypted/satori-source-trial.key
release=$1
test "${#release}" -eq 64
case "$release" in *[!a-f0-9]*) exit 1;; esac
wheel=tdjson-1.8.67-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
echo "3dd10a16b2d0ee42fd12d05dcb7b0e0ba2f85f6dd6a8808054f7431e31ab5e36  $wheel" | sha256sum -c - >/dev/null
if ! test -e "$base/.owner"; then
    for item in "$base" "$key" "$units/satori-source-trial.socket" "$units/satori-source-trial.service" /var/lib/private/satori-source-trial /var/lib/satori-source-trial; do
        if test -e "$item" || test -L "$item"; then echo 'Occupied trial namespace' >&2; exit 1; fi
    done
    install -d -m 0755 "$base"
    install -m 0600 /dev/null "$base/.owner"
fi
test ! -L "$base" && test ! -L "$base/.owner" && test "$(stat -c '%u:%a' "$base/.owner")" = 0:600
install -d -m 0755 "$base/releases"
if ! test -d "$base/releases/$release"; then
    stage=$(mktemp -d "$base/releases/.build.XXXXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    install -m 0644 accounts.py telegram_source.py source_service.py relay.py phone.py "$stage/"
    /usr/bin/python3 -I -B ./stage_core.py /opt/satori-mobile/code "$stage/code"
    chmod -R a=rX,u+w "$stage/code"
    install -d -m 0755 "$stage/vendor"
    /usr/bin/python3 -I -B -m zipfile -e "$wheel" "$stage/vendor"
    chmod -R a=rX,u+w "$stage/vendor"
    chmod 0755 "$stage"
    /opt/satori-mobile/venv/bin/python -I -B - "$stage" <<'VERIFY'
import json, sys
from pathlib import Path
p=Path(sys.argv[1])
sys.path[:0]=[str(p),str(p/"vendor"),str(p/"code/src")]
sys.path.append("/usr/lib/python3/dist-packages")
import source_service,tdjson
from inspect import signature
from satori.server.mobile_operator import MobileOperator
from satori.server.mobile_operator import CalendarSelection
from satori.server import mobile_meeting_create
from satori.application.assistant.source_answer_contracts import SourceObservation
from datetime import datetime, UTC
from zoneinfo import ZoneInfo
ZoneInfo("Europe/Moscow")
reference="telegram:"+"a"*64
SourceObservation(source="telegram", source_ref=reference, telegram_reply_to_ref=reference, observed_at=datetime.now(UTC), completeness="complete")
assert "allow_meeting_create" in CalendarSelection.model_fields
assert "meeting_selection" in signature(MobileOperator).parameters
opt=json.loads(tdjson.td_execute(b'{"@type":"getOption","name":"version"}'))
assert opt.get("value")=="1.8.67", "Unexpected TDLib version"
VERIFY
    mv -T "$stage" "$base/releases/$release"
fi
if ! test -f "$key"; then
    if test -e /var/lib/private/satori-source-trial/accounts.v1; then
        echo 'Existing accounts require the original encryption key' >&2; exit 1
    fi
    install -d -m 0700 /etc/credstore.encrypted
    keytemp=$(mktemp -d /etc/credstore.encrypted/.satori-source.XXXXXXXX)
    if ! head -c 32 /dev/urandom | systemd-creds encrypt --name=accounts-key --with-key=host - "$keytemp/key"; then
        rm -rf -- "$keytemp"; exit 1
    fi
    chmod 0600 "$keytemp/key"
    mv -T "$keytemp/key" "$key"
    rmdir "$keytemp"
fi
previous=$(readlink "$base/current" || true)
case "$previous" in ""|"releases/$release") ;; releases/*) test -d "$base/$previous";; *) exit 1;; esac
for kind in socket service; do
    target="$units/satori-source-trial.$kind"
    if test -e "$target" && ! cmp -s "$target" "satori-source-trial.$kind"; then
        test "$kind" = service
        printf '66b88632612c668ecafa5ad598a54a20dea7527f373a00d9e3517e5ff5488250  %s\n' "$target" | sha256sum -c - >/dev/null
    fi
done
changed=no
if test "$previous" != "releases/$release"; then
    ln -s "releases/$release" "$base/.select.$$"
    mv -Tf "$base/.select.$$" "$base/current"
    changed=yes
fi
for kind in socket service; do
    target="$units/satori-source-trial.$kind"
    if ! cmp -s "$target" "satori-source-trial.$kind"; then install -m 0644 "satori-source-trial.$kind" "$target"; fi
done
systemctl daemon-reload
systemctl enable --now satori-source-trial.socket >/dev/null
systemctl add-wants multi-user.target satori-source-trial.service >/dev/null
start_ok=yes
if test "$changed" = yes && systemctl is-active --quiet satori-source-trial.service; then
    systemctl restart satori-source-trial.service || start_ok=no
fi
if test "$start_ok" != yes || ! printf '%s\n' '{"op":"ping"}' | runuser -u satori-admin -- /usr/bin/python3 -I -B "$base/current/relay.py" | grep -q '"satori-source-trial"'; then
    if test -n "$previous" && test "$changed" = yes; then
        ln -s "$previous" "$base/.restore.$$"
        mv -Tf "$base/.restore.$$" "$base/current"
        systemctl restart satori-source-trial.service
    fi
    echo 'Test socket health check failed' >&2; exit 1
fi
echo 'Satori source trial ready'
