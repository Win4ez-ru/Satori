# Fixed destination on the existing VPS, activated only for a successful phone trial.
set -euo pipefail
export LC_ALL=C
umask 077
host=$1
ip=$2
dir=/etc/satori-phone-https
units=/etc/systemd/system
name=satori-phone-alternate
sock=$name.socket
worker=$name@.service
fail() { echo "$*" >&2; exit 1; }
[[ $(id -u) == 0 && $(hostname) == "$host" && ! -L $dir && $(stat -c '%u:%a' "$dir") == 0:700 && $(cat "$dir/address") == "$ip" ]] || fail 'Проверь идентификатор VPS.'
exec 9>/run/lock/satori-phone-alternate.lock
flock -n 9 || fail 'Мастер уже проверяет запасной вход.'
systemctl is-active --quiet satori-phone-https.socket
systemctl is-active --quiet satori-source-trial.service
ufw status | grep -Fx 'Status: active' >/dev/null || fail 'UFW должен быть активен.'
wan=$(ip -o -4 addr show scope global | awk -v ip="$ip" 'split($4,a,"/") && a[1]==ip {print $2}')
[[ $wan =~ ^[[:alnum:]_.-]+$ ]] || fail 'На VPS отсутствует публичный адрес.'
ipt=/usr/sbin/iptables
"$ipt" -w 5 -S ufw-user-input >/dev/null
rule=(-i "$wan" -d "$ip/32" -p tcp --dport 8443 -m comment --comment satori-alt-trial -j ACCEPT)
allow=(allow in on "$wan" to "$ip" port 8443 proto tcp)
stage=$(mktemp -d /etc/.satori-alt.XXXXXXXX)
timer=satori-phone-alt-rollback-$$
installed=()
started=no
timed=no
ufw_added=no
was_enabled=no
finish() {
    local rc=$? file
    trap - EXIT
    if [[ $was_enabled == no ]] && ! systemctl is-enabled --quiet "$sock"; then
        if [[ $started == yes ]]; then systemctl stop "$sock" || rc=1; fi
        if [[ $ufw_added == yes ]]; then ufw --force delete "${allow[@]}" || rc=1; fi
        for file in "${installed[@]}"; do rm -f -- "$file"; done
        if (( ${#installed[@]} )); then systemctl daemon-reload || rc=1; fi
    fi
    if [[ $timed == yes ]]; then
        if "$ipt" -w 5 -C ufw-user-input "${rule[@]}" 2>/dev/null; then
            "$ipt" -w 5 -D ufw-user-input "${rule[@]}" || rc=1
        fi
        systemctl stop "$timer.timer" || true
    fi
    rm -rf -- "$stage"
    exit "$rc"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM
printf '%s' "$3" >"$stage/entry.py"
cat >"$stage/$sock" <<EOF
[Unit]
Description=Satori alternate HTTPS entry
Requisite=satori-phone-https.socket
After=satori-phone-https.socket
PartOf=satori-phone-https.socket

[Socket]
ListenStream=$ip:8443
FreeBind=yes
Accept=yes
MaxConnections=16
MaxConnectionsPerSource=4

[Install]
WantedBy=sockets.target
EOF
cat >"$stage/$worker" <<EOF
[Unit]
Description=Satori fixed HTTPS destination
PartOf=$sock

[Service]
StandardInput=socket
StandardOutput=null
StandardError=null
LoadCredential=entry.py:$dir/connect-entry-v1.py
ExecStart=/usr/bin/python3 -I -B %d/entry.py
DynamicUser=yes
User=satori-https-hop
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateDevices=yes
PrivateTmp=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_INET AF_UNIX
RuntimeMaxSec=75s
MemoryMax=64M
TasksMax=4
LimitCORE=0
EOF
for item in "$sock:$units/$sock" "$worker:$units/$worker" "entry.py:$dir/connect-entry-v1.py"; do
    file=${item#*:}
    if [[ -e $file || -L $file ]]; then
        [[ -f $file && ! -L $file && $(stat -c %u "$file") == 0 ]] && cmp -s "$stage/${item%%:*}" "$file" || fail 'Имя запасного входа уже занято.'
    elif [[ $file == "$units/"* ]]; then
        [[ -z $(systemctl show -p FragmentPath --value "${item%%:*}") ]] || fail 'Обнаружена другая служба с таким именем.'
    fi
done
if systemctl is-enabled --quiet "$sock"; then was_enabled=yes; fi
if ! systemctl is-active --quiet "$sock"; then
    [[ -z $(ss -H -ltn 'sport = :8443') ]] || fail 'Порт 8443 занят другой службой.'
elif [[ $was_enabled != yes ]]; then
    fail 'Запасной вход уже используется незавершённой проверкой.'
fi
for item in "$sock:$units/$sock" "$worker:$units/$worker" "entry.py:$dir/connect-entry-v1.py"; do
    file=${item#*:}
    if [[ ! -e $file ]]; then
        install -m 0644 "$stage/${item%%:*}" "$file"
        installed+=("$file")
    fi
done
systemctl daemon-reload
if [[ $was_enabled == no ]]; then
    if "$ipt" -w 5 -C ufw-user-input "${rule[@]}" 2>/dev/null; then fail 'Обнаружено прежнее временное правило.'; fi
    systemd-run --quiet --unit="$timer" --on-active=6min /bin/bash -c '
        socket=$1; shift
        systemctl is-enabled --quiet "$socket" || systemctl stop "$socket"
        if /usr/sbin/iptables -w 5 -C ufw-user-input "$@" 2>/dev/null; then /usr/sbin/iptables -w 5 -D ufw-user-input "$@"; fi
    ' rollback "$sock" "${rule[@]}"
    timed=yes
fi
systemctl start "$sock"
started=yes
# Exercise CONNECT and the enrolled server before permitting any public inbound request.
python3 -I -B - "$ip" "$dir/server.pem" <<'PY'
import socket, ssl, sys
ip, cert = sys.argv[1:]
ctx = ssl.create_default_context(cafile=cert)
ctx.minimum_version = ssl.TLSVersion.TLSv1_3
with socket.create_connection((ip, 8443), timeout=8) as tcp:
    tcp.sendall(b"CONNECT satori.invalid:443 HTTP/1.1\r\nHost: satori.invalid:443\r\n\r\n")
    with tcp.makefile("rb", buffering=0) as reply:
        if reply.readline(128) != b"HTTP/1.1 200 Connection Established\r\n" or reply.readline(4) != b"\r\n":
            sys.exit("Локальная проверка запасного входа не прошла.")
    try:
        with ctx.wrap_socket(tcp, server_hostname=ip) as tls:
            tls.sendall(b"GET /v1/status HTTP/1.0\r\n\r\n")
            tls.recv(1)
    except ssl.SSLError as exc:
        if exc.reason != "TLSV13_ALERT_CERTIFICATE_REQUIRED": raise
    else: sys.exit("Сервер не подтвердил обязательную проверку сертификата iPhone.")
PY
if [[ $was_enabled == yes ]]; then
    echo 'Запасной вход уже включён. На iPhone нажми «Проверить запасной вход».'
    exit 0
fi
"$ipt" -w 5 -A ufw-user-input "${rule[@]}"
echo 'На iPhone открой Сатори Тест → Настройки → Проверить запасной вход.'
echo 'Если iPhone показал «Запасной вход работает», введи да. При ошибке нажми Enter для отката.'
if IFS= read -r -t 240 answer && [[ $answer == да ]]; then
    change=$(ufw "${allow[@]}" comment 'Satori alternate HTTPS')
    if [[ $change == *'Rule added'* ]]; then ufw_added=yes; fi
    systemctl enable "$sock"
    systemctl is-enabled --quiet "$sock"
    echo 'Запасной вход сохранён. Продолжай привязку в этой вкладке.'
else
    echo 'Закрываю временный запасной вход.'
    exit 20
fi
