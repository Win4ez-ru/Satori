#!/bin/sh
set -eu
umask 022
cd "$(dirname "$0")"
test "$(id -u)" -eq 0
test "$(uname -sm)" = "Linux x86_64"
test -d /run/systemd/system
test -x /usr/bin/openssl
python3.12 -c 'import sys, venv; assert sys.version_info[:2] == (3,12)'
sha256sum -c SHA256SUMS >/dev/null
fingerprint=$(sha256sum SHA256SUMS | cut -d' ' -f1)
dest=/opt/satori-mobile
unit=/etc/systemd/system/satori-mobile.service
state=/var/lib/satori-mobile
marker=$dest/.satori-install
exec 9>/run/lock/satori-mobile-installer.lock
flock -n 9 || { echo 'Another Satori installation is in progress' >&2; exit 1; }
fail() { echo "$1" >&2; exit 1; }
if test -d "$dest" && ! test -L "$dest" && test "$(stat -c '%u:%a' "$dest")" = "0:755" && test -f "$marker" && ! test -L "$marker" && test "$(stat -c '%u:%a' "$marker")" = "0:600" && test "$(cat "$marker")" = "$fingerprint"; then
    if test -f "$dest/install-complete"; then
        cmp -s "$unit" satori-mobile.service || fail "Existing unit differs from the installed bundle"
        echo 'This exact Satori release is already installed'
        exit 0
    fi
    echo 'Resuming this Satori release installation'
else
    for name in "$dest" "$unit" "$unit.d" "$state" /run/satori-mobile; do
        if test -e "$name" || test -L "$name"; then fail "Occupied Satori namespace: $name"; fi
    done
    if systemctl cat satori-mobile.service >/dev/null 2>&1 || getent passwd satori-mobile >/dev/null || getent group satori-mobile >/dev/null; then
        fail "Existing Satori unit or account needs operator review"
    fi
fi
# Actual bind catches listeners and wildcard collisions missed by string-based ss parsing.
python3.12 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",8766)); s.close()' || fail "Loopback port 8766 is in use"
if ! test -d "$dest"; then
    stage=$(mktemp -d /opt/.satori-mobile-install.XXXXXXXX)
    trap 'test -z "${stage:-}" || { rm -f "$stage/.satori-install"; rmdir "$stage"; }' EXIT
    printf '%s\n' "$fingerprint" > "$stage/.satori-install"
    chmod 0600 "$stage/.satori-install"
    chmod 0755 "$stage"
    mv -T "$stage" "$dest"
    stage=''
fi
# This namespace was absent at enrollment and has our exact root-owned manifest marker.
if systemctl is-active --quiet satori-mobile; then fail 'Refusing to modify the running service'; fi
if test -L "$dest/code" || test -L "$dest/venv" || test -L "$dest/satori_service.py"; then fail 'Unexpected path type'; fi
install -d -o root -g root -m 0755 "$dest/code"
cp -R code/. "$dest/code/"
chmod -R a=rX,u+w "$dest/code"
install -o root -g root -m 0644 satori_service.py "$dest/satori_service.py"
python3.12 -m venv --without-pip "$dest/venv"
"$dest/venv/bin/python" -I -B bootstrap/pip-26.1.2-py3-none-any.whl/pip --isolated install --no-index --force-reinstall --no-deps --no-compile --require-hashes -r requirements-linux.txt
"$dest/venv/bin/python" -I -B bootstrap/pip-26.1.2-py3-none-any.whl/pip --isolated check
"$dest/venv/bin/python" -I -B -c "import sys; sys.path.insert(0,'/opt/satori-mobile/code/src'); from satori.server.mobile_operator import MobileOperator"
if ! getent group satori-mobile >/dev/null; then groupadd --system satori-mobile; fi
if ! getent passwd satori-mobile >/dev/null; then
    useradd --system --gid satori-mobile --home-dir "$state" --no-create-home --shell /usr/sbin/nologin satori-mobile
fi
test "$(id -gn satori-mobile)" = satori-mobile
test "$(id -u satori-mobile)" -ne 0
test "$(getent passwd satori-mobile | cut -d: -f6,7)" = "$state:/usr/sbin/nologin"
if test -e "$state" || test -L "$state"; then
    test -d "$state" && ! test -L "$state" && test "$(stat -c '%U:%G:%a' "$state")" = 'satori-mobile:satori-mobile:700' || fail 'State directory ownership mismatch'
else
    install -d -o satori-mobile -g satori-mobile -m 0700 "$state"
fi
if test -e "$unit" || test -L "$unit"; then
    test -f "$unit" && ! test -L "$unit" && cmp -s satori-mobile.service "$unit" || fail 'Unit path or contents differ'
else
    install -o root -g root -m 0644 satori-mobile.service "$unit"
fi
systemd-analyze verify "$unit"
systemctl daemon-reload
install -o root -g root -m 0600 /dev/null "$dest/install-complete"
echo 'Satori installed. Initialize an empty isolated profile or separately restore a qualifying profile before starting.'
