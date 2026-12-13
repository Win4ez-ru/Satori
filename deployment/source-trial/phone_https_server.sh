# Run through the existing pinned SSH connection with the owner's sudo.
set -euo pipefail
umask 077
host=$1
ip=$2
ca_file=$3
expected_ca_digest=$4
unit=satori-phone-https
source_unit=satori-source-trial.service
units=/etc/systemd/system
dir=/etc/satori-phone-https
dropin=$units/$source_unit.d/50-satori-phone-https.conf
fail() { echo "$*" >&2; exit 1; }
[[ $(id -u) == 0 && $(hostname) == "$host" ]] || fail 'Неверный сервер или пользователь.'
exec 9>/run/lock/satori-phone-https.lock
flock -n 9 || fail 'Другой мастер уже настраивает HTTPS.'
wan=$(ip -o -4 addr show scope global | awk -v ip="$ip" 'split($4,a,"/") && a[1]==ip {print $2}')
[[ $wan =~ ^[[:alnum:]_.-]+$ ]] || fail 'Публичный IP отсутствует на этом VPS.'
ufw status | grep -Fx 'Status: active' >/dev/null || fail 'UFW не активен. Требуется проверка правил VPS.'
proxy=/usr/lib/systemd/systemd-socket-proxyd
[[ -x $proxy ]] || proxy=/lib/systemd/systemd-socket-proxyd
[[ -x $proxy ]] || fail 'На VPS отсутствует systemd-socket-proxyd.'
stage=$(mktemp -d /etc/.satori-https.XXXXXXXX)
enable_started=no
firewall_added=no
added_dropin=no
installed_units=no
finish() {
    local rc=$?
    if (( rc != 0 )); then
        if [[ $enable_started == yes ]]; then systemctl disable --now "$unit.socket" || true; fi
        if [[ $firewall_added == yes ]]; then
            ufw --force delete allow in on "$wan" to "$ip" port 443 proto tcp || true
        fi
        if [[ $added_dropin == yes ]]; then rm -f -- "$dropin"; fi
        if [[ $installed_units == yes ]]; then rm -f -- "$units/$unit.socket" "$units/$unit.service"; fi
        systemctl daemon-reload
        if [[ $added_dropin == yes ]]; then systemctl restart "$source_unit" || true; fi
    fi
    rm -rf -- "$stage"
}
trap finish EXIT
install -m 0600 -- "$ca_file" "$stage/client-ca.pem"
printf '%s  %s\n' "$expected_ca_digest" "$stage/client-ca.pem" | sha256sum -c - >/dev/null
openssl x509 -in "$stage/client-ca.pem" -noout -checkend 86400 >/dev/null
if [[ ! -e $dir ]]; then
    for path in "$units/$unit.socket" "$units/$unit.service" "$dropin"; do
        [[ ! -e $path && ! -L $path ]] || fail 'Имя службы HTTPS уже занято.'
    done
    [[ -z $(ss -H -ltn 'sport = :443') ]] || fail 'TCP 443 занят. Действующий сервис сохранён.'
    install -d -m 0700 "$stage/identity"
    cp "$stage/client-ca.pem" "$stage/identity/client-ca.pem"
    openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days 365 -subj "/CN=$ip" \
        -addext "subjectAltName=IP:$ip" -addext 'basicConstraints=critical,CA:FALSE' \
        -addext 'keyUsage=critical,digitalSignature,keyEncipherment' -addext 'extendedKeyUsage=serverAuth' \
        -keyout "$stage/identity/server.key" -out "$stage/identity/server.pem" 2>/dev/null
    printf '%s\n' "$ip" >"$stage/identity/address"
    mv -T -- "$stage/identity" "$dir"
fi
[[ ! -L $dir && $(stat -c '%u:%a' "$dir") == 0:700 && $(cat "$dir/address") == "$ip" ]] ||
    fail 'Существующая конфигурация HTTPS отличается.'
cmp -s "$stage/client-ca.pem" "$dir/client-ca.pem" || fail 'Вход уже закреплён за другим профилем iPhone.'
openssl x509 -in "$dir/server.pem" -noout -checkend 86400 >/dev/null ||
    fail 'Сертификат VPS требует обновления.'
cat >"$stage/socket" <<EOF
[Unit]
Description=Satori iPhone mutual TLS socket

[Socket]
ListenStream=$ip:443
FreeBind=yes

[Install]
WantedBy=sockets.target
EOF
cat >"$stage/service" <<EOF
[Unit]
Description=Satori iPhone encrypted TCP forwarding
Requires=$source_unit
After=$source_unit

[Service]
ExecStart=$proxy --connections-max=32 127.0.0.1:18767
DynamicUser=yes
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateDevices=yes
PrivateTmp=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_INET AF_UNIX
Restart=on-failure
EOF
cat >"$stage/dropin" <<EOF
[Service]
Environment=SATORI_HTTPS_HOST=$ip
LoadCredential=https-server-cert:$dir/server.pem
LoadCredential=https-server-key:$dir/server.key
LoadCredential=https-client-ca:$dir/client-ca.pem
EOF
for pair in "socket:$units/$unit.socket" "service:$units/$unit.service" "dropin:$dropin"; do
    dest=${pair#*:}
    [[ ! -L $dest ]] || fail 'Конфликт пути службы HTTPS.'
    if [[ -e $dest ]]; then cmp -s "$stage/${pair%%:*}" "$dest" || fail 'Конфликт конфигурации HTTPS.'; fi
done
if [[ ! -e "$units/$unit.socket" ]]; then
    [[ ! -e "$units/$unit.service" && -z $(ss -H -ltn 'sport = :443') ]] || fail 'TCP 443 или служба заняты.'
    installed_units=yes
    install -m 0644 "$stage/service" "$units/$unit.service"
    install -m 0644 "$stage/socket" "$units/$unit.socket"
fi
if [[ ! -e $dropin ]]; then
    [[ -z $(ss -H -ltn 'sport = :18767') ]] || fail 'Локальный порт HTTPS занят.'
    install -d -m 0755 "$(dirname "$dropin")"
    install -m 0644 "$stage/dropin" "$dropin"
    added_dropin=yes
fi
systemctl daemon-reload
if [[ $added_dropin == yes ]]; then systemctl restart "$source_unit"; fi
expected_pin=$(openssl x509 -in "$dir/server.pem" -outform DER | sha256sum | cut -d' ' -f1)
printf '%s\n' '{"op":"phone-command","command":{"operation":"endpoint"}}' |
    runuser -u satori-admin -- /usr/bin/python3 -I -B /opt/satori-source-trial/current/relay.py |
    python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(d != {"endpoint":"https://"+sys.argv[1]+":443","sha256":sys.argv[2]})' "$ip" "$expected_pin" ||
    fail 'Бэкенд не подтвердил ожидаемый сертификат и адрес.'
# Require an anonymous TLS 1.3 request to fail before any HTTP response.
python3 - "$ip" "$dir/server.pem" <<'PY'
import socket, ssl, sys
context = ssl.create_default_context(cafile=sys.argv[2])
context.minimum_version = ssl.TLSVersion.TLSv1_3
try:
    with socket.create_connection(("127.0.0.1", 18767), timeout=5) as tcp:
        with context.wrap_socket(tcp, server_hostname=sys.argv[1]) as channel:
            channel.sendall(b"GET /v1/status HTTP/1.1\r\nHost: "+sys.argv[1].encode()+b"\r\n\r\n")
            channel.recv(1)
            sys.exit("Не подтверждён обязательный клиентский сертификат")
except ssl.SSLError as error:
    if error.reason != "TLSV13_ALERT_CERTIFICATE_REQUIRED":
        raise
PY
if ! systemctl is-active --quiet "$unit.socket"; then
    enable_started=yes
    systemctl enable --now "$unit.socket"
fi
rule=$(LC_ALL=C ufw allow in on "$wan" to "$ip" port 443 proto tcp comment 'Satori iPhone mTLS')
if [[ $rule == *'Rule added'* ]]; then firewall_added=yes; fi
systemctl is-active --quiet "$source_unit"
systemctl is-active --quiet "$unit.socket"
echo 'Мобильный вход HTTPS запущен с обязательным сертификатом iPhone.'
