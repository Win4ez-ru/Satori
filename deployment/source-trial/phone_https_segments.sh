# One reversible trial on the dedicated Satori listener. Keep only after the iPhone confirms mTLS.
set -euo pipefail
export LC_ALL=C
umask 077
host=$1
ip=$2
[[ $(id -u) == 0 && $(hostname) == "$host" && $(cat /etc/satori-phone-https/address) == "$ip" ]] || exit 1
socket=satori-phone-https.socket
unit=satori-phone-https-segments.service
file=/etc/systemd/system/$unit
systemctl is-active --quiet "$socket"
wan=$(ip -o -4 addr show scope global | awk -v ip="$ip" 'split($4,a,"/") && a[1]==ip {print $2}')
[[ $wan =~ ^[[:alnum:]_.-]+$ ]] || { echo 'Не найден интерфейс публичного адреса.'; exit 1; }
ipt=/usr/sbin/iptables
[[ -x $ipt ]]
exec 9>/run/lock/satori-phone-https-segments.lock
flock -n 9 || { echo 'Проверка уже выполняется.'; exit 1; }
rule=(-o "$wan" -s "$ip/32" -p tcp --sport 443 --tcp-flags SYN,ACK,RST SYN,ACK
      -m tcpmss --mss 1201:65535 -m comment --comment satori-iphone-mss -j TCPMSS --set-mss 1200)
stage=$(mktemp -d /etc/.satori-segments.XXXXXXXX)
timer=satori-phone-segments-rollback-$$
created=no
trial=no
scheduled=no
finish() {
    local status=$?
    trap - EXIT HUP INT TERM
    if [[ $trial == yes ]] && ! systemctl is-enabled --quiet "$unit"; then
        systemctl stop "$unit" || true
        if "$ipt" -w 5 -t mangle -C OUTPUT "${rule[@]}" 2>/dev/null; then
            "$ipt" -w 5 -t mangle -D OUTPUT "${rule[@]}" || {
                echo 'Не удалось восстановить прежний MSS.' >&2
                exit 1
            }
        fi
        echo 'Временное ограничение размера TCP-сегмента снято.'
    fi
    if [[ $created == yes ]] && ! systemctl is-enabled --quiet "$unit"; then
        if cmp -s "$stage/unit" "$file"; then rm -f -- "$file"; systemctl daemon-reload; fi
    fi
    if [[ $scheduled == yes ]]; then systemctl stop "$timer.timer" || true; fi
    rm -rf -- "$stage"
    exit "$status"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM
cat >"$stage/unit" <<EOF
[Unit]
Description=TCP segment size for Satori iPhone HTTPS
BindsTo=$socket
After=ufw.service $socket

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$ipt -w 5 -t mangle -I OUTPUT 1 ${rule[*]}
ExecStop=$ipt -w 5 -t mangle -D OUTPUT ${rule[*]}

[Install]
WantedBy=$socket
EOF
if [[ -e $file || -L $file ]]; then
    [[ ! -L $file ]] && cmp -s "$stage/unit" "$file" || { echo 'Имя службы занято.'; exit 1; }
fi
if systemctl is-enabled --quiet "$unit"; then
    "$ipt" -w 5 -t mangle -C OUTPUT "${rule[@]}" || { echo 'Правило MSS отсутствует у включённой службы.'; exit 1; }
    echo 'Ограничение MSS уже сохранено.'
    /bin/bash -c "$4" satori-observe "$host" "$ip" "$3"
    exit 0
fi
if "$ipt" -w 5 -t mangle -C OUTPUT "${rule[@]}" 2>/dev/null; then
    echo 'Правило уже существует вне подтверждённой службы.'; exit 1
fi
if [[ ! -e $file ]]; then
    install -m 0644 "$stage/unit" "$file"
    created=yes
fi
systemctl daemon-reload
# A disconnected SSH session or a killed shell must not leave an unconfirmed rule active.
systemd-run --quiet --unit="$timer" --on-active=4min /bin/sh -c \
    "systemctl is-enabled --quiet $unit || systemctl stop $unit"
scheduled=yes
trial=yes
systemctl start "$unit"
"$ipt" -w 5 -t mangle -C OUTPUT "${rule[@]}"
echo 'Временно включён MSS 1200 для новых подключений к Сатори.'
/bin/bash -c "$4" satori-observe "$host" "$ip" "$3"
echo 'Если iPhone показал «HTTPS работает», введи да для сохранения. Для отката нажми Enter.'
answer=
if IFS= read -r -t 90 answer && [[ $answer == да ]]; then
    systemctl enable "$unit"
    systemctl is-enabled --quiet "$unit"
    echo 'Размер сегмента для Сатори сохранён и будет восстановлен при запуске сокета.'
fi
