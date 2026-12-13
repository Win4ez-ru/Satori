# Executed on the selected Ubuntu VPS by phone_vpn.py with the owner's sudo.
set -euo pipefail
export LC_ALL=C
umask 077
expected_host=$1
public_ip=$2
phone_key=$3
iface=wg-satori
unit=wg-quick@$iface.service
vpn_ip=10.77.53.1
phone_ip=10.77.53.2
port=51821
config=/etc/wireguard/$iface.conf

fail() { echo "$*" >&2; exit 1; }
[[ $(hostname) == "$expected_host" && $(id -u) == 0 ]] || fail 'Проверь сервер и sudo.'
show_status() {
    printf 'Endpoint: %s:%s\n' "$public_ip" "$(wg show "$iface" listen-port)"
    printf 'Публичный ключ сервера: %s\n' "$(wg show "$iface" public-key)"
    printf 'Адрес iPhone: %s/32\nРазрешённые IP (Allowed IPs): %s/32\n' "$phone_ip" "$vpn_ip"
    printf 'Persistent Keepalive: 25\n'
    local stamp
    stamp=$(wg show "$iface" latest-handshakes | awk 'NR==1 {print $2}')
    if [[ ${stamp:-0} -gt 0 ]]; then
        printf 'Последнее рукопожатие: %s\n' "$(date -u -d "@$stamp" '+%F %T UTC')"
    else
        echo 'Ждём первого подключения iPhone.'
    fi
}
diagnose_route() {
    local route result rc states filter i initial_stamp final_stamp fresh
    if [[ $(wg show "$iface" listen-port) != "$port" ]]; then
        echo 'Итог: активный порт WireGuard на VPS отличается от порта профиля iPhone.'
        return
    fi
    if ! wg show "$iface" allowed-ips | awk -v ip="$phone_ip/32" '
        NR == 1 && NF == 2 && $2 == ip { valid=1 } END { exit !(valid && NR == 1) }
    '; then
        echo 'Итог: адрес 10.77.53.2/32 на VPS не закреплён за единственным пиром Сатори.'
        return
    fi
    route=$(ip -4 route get "$phone_ip" from "$vpn_ip" 2>/dev/null |
        awk '{for (i=1; i<NF; i++) if ($i=="dev") {print $(i+1); exit}}') || route=""
    if [[ $route != "$iface" ]]; then
        printf 'Итог: обратный маршрут VPS к %s не проходит через %s.\n' "$phone_ip" "$iface"
        return
    fi
    initial_stamp=$(wg show "$iface" latest-handshakes | awk 'NR==1 {print $2}')
    echo 'Сейчас включи туннель Сатори на iPhone и открой в Safari https://10.77.53.1:18766/v1/status. Наблюдаю 40 секунд.'
    if ! command -v tcpdump >/dev/null; then
        states=$(for ((i=0; i<40; i++)); do
            ss -H -4 -nt 'sport = :18766' | awk -v local="$vpn_ip:18766" -v peer="$phone_ip:" \
                '$4 == local && index($5,peer) == 1 { print $1 }'
            sleep 1
        done | sort -u | paste -sd, -)
        result="состояния TCP с iPhone: ${states:-не замечены при опросе}"
    else
        # Only the dedicated UDP handshake types and the private phone/HTTPS tuple.
        filter="ip and ((udp and ((dst host $public_ip and dst port $port and udp[8:4] = 0x01000000) or (src host $public_ip and src port $port and udp[8:4] = 0x02000000))) or (tcp and ((src host $phone_ip and dst host $vpn_ip and dst port 18766) or (src host $vpn_ip and src port 18766 and dst host $phone_ip))))"
        result=$(timeout 40 tcpdump -p -nn -l -t -s 128 -i any "$filter" | awk -v server="$vpn_ip.18766" -v public="$public_ip.$port" '
        {
            for (i=1; i+3<=NF && $i!="IP"; i++) {}
            if ($i != "IP") next
            src=$(i+1)
            dst=$(i+3)
            if (dst == public ":") { wg_in++; next }
            if (src == public) { wg_out++; next }
            incoming = (dst == server ":")
            if (!incoming && src != server) next
            if (incoming && /Flags \[S/) syn++
            if (!incoming && /Flags \[S[^]]*\./) reply++
            if (/Flags \[[^]]*R/) reset++
            if ($0 ~ /length [1-9][0-9]*([ :,]|$)/) {
                if (incoming) from_phone++
                else from_server++
            }
        }
        END { printf "попытки WireGuard на порту VPS=%d, ответы WireGuard с VPS=%d, SYN с iPhone=%d, SYN-ACK с VPS=%d, пакеты с данными с iPhone=%d, с VPS=%d, сбросы=%d", wg_in, wg_out, syn, reply, from_phone, from_server, reset }
    ') && rc=0 || rc=$?
        if [[ $rc != 0 && $rc != 124 ]]; then
            fail 'Итог: не удалось наблюдать попытку подключения на VPS.'
        fi
    fi
    final_stamp=$(wg show "$iface" latest-handshakes | awk 'NR==1 {print $2}')
    fresh=нет
    if [[ $final_stamp -gt $initial_stamp ]]; then fresh=да; fi
    printf 'Итог: новое рукопожатие с пиром iPhone=%s, %s.\n' "$fresh" "$result"
}
if [[ -z $phone_key ]]; then
    systemctl is-active --quiet "$unit" || fail 'Туннель пока не запущен.'
    show_status
    listeners=$(ss -H -4 -ltn 'sport = :18766' | awk '{print $4}')
    if grep -Fxq "$vpn_ip:18766" <<< "$listeners"; then
        printf 'TCP Сатори: порт %s:18766 слушает на VPS.\n' "$vpn_ip"
    elif [[ $listeners == '127.0.0.1:18766' ]]; then
        printf 'TCP Сатори: порт слушает только на 127.0.0.1. Для iPhone нужен %s:18766.\n' "$vpn_ip"
    else
        printf 'TCP Сатори: отдельный слушатель на %s:18766 не найден.\n' "$vpn_ip"
    fi
    if [[ ${4:-} == diagnose ]]; then diagnose_route; fi
    exit
fi
[[ $phone_key =~ ^[A-Za-z0-9+/]{43}=$ ]] || fail 'Некорректный публичный ключ.'
exec 9>/run/lock/satori-phone-vpn.lock
flock -n 9 || fail 'Настройка уже выполняется.'
wan=$(ip -o -4 addr show scope global | awk -v ip="$public_ip" 'split($4,a,"/") && a[1]==ip {print $2}')
[[ $wan =~ ^[a-zA-Z0-9_.-]+$ ]] || fail 'Публичный IP отсутствует на интерфейсе VPS.'
ufw status | grep -Fx 'Status: active' >/dev/null || fail 'Требуется отдельная настройка действующего межсетевого экрана.'
ip -j -4 route show table all | python3 -c '
import ipaddress, json, sys
network = ipaddress.ip_network("10.77.53.0/30")
for route in json.load(sys.stdin):
    dst = route.get("dst", "default")
    if dst != "default" and route.get("dev") != "wg-satori":
        if network.overlaps(ipaddress.ip_network(dst, strict=False)):
            sys.exit("Сеть 10.77.53.0/30 уже занята другим маршрутом.")
'
marker='# Satori iPhone private route v1'
if [[ -e $config || -L $config ]]; then
    [[ -f $config && ! -L $config && $(head -1 "$config") == "$marker" ]] ||
        fail 'Существующая конфигурация wg-satori не принадлежит этому установщику.'
    grep -Fxq "PublicKey = $phone_key" "$config" ||
        fail 'Туннель уже привязан к другому ключу. Существующая привязка сохранена.'
elif ip link show "$iface" >/dev/null 2>&1; then
    fail 'Имя интерфейса уже занято.'
fi
if ! systemctl is-active --quiet "$unit"; then
    [[ -z $(ss -H -lun "sport = :$port") ]] || fail 'UDP-порт 51821 уже занят.'
    if command -v nft >/dev/null && nft list table inet satori_phone >/dev/null 2>&1; then
        fail 'Таблица satori_phone уже существует без активного туннеля. Нужна сверка.'
    fi
fi
if ! command -v wg-quick >/dev/null || ! command -v nft >/dev/null; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends wireguard-tools nftables
fi
if [[ ! -e $config ]]; then
    install -d -m 0700 /etc/wireguard
    stage=$(mktemp -d /etc/wireguard/.satori-phone.XXXXXXXX)
    tmp=$stage/$iface.conf
    trap 'rm -f -- "$tmp"; rmdir -- "$stage"' EXIT
    # Apply the tunnel policy before assigning its IP. UFW continues to own host access.
    rules="create table inet satori_phone; add chain inet satori_phone incoming { type filter hook prerouting priority -310; policy accept; }; add rule inet satori_phone incoming iifname \"$iface\" ip saddr $phone_ip ip daddr $vpn_ip tcp dport 18766 accept; add rule inet satori_phone incoming iifname \"$iface\" drop"
    nft -c "$rules"
    {
        echo "$marker"
        echo '[Interface]'
        echo "Address = $vpn_ip/30"
        echo "ListenPort = $port"
        printf 'PrivateKey = '; wg genkey
        echo "PreUp = nft '$rules'"
        echo 'PostDown = nft delete table inet satori_phone'
        echo '[Peer]'
        echo "PublicKey = $phone_key"
        echo "AllowedIPs = $phone_ip/32"
    } > "$tmp"
    wg-quick strip "$tmp" >/dev/null
    ln "$tmp" "$config"
fi
if systemctl is-active --quiet "$unit"; then
    [[ $(wg show "$iface" peers) == "$phone_key" ]] || fail 'Активный peer отличается от конфигурации.'
else
    if ! systemctl start "$unit"; then
        # PreUp creates our table before assigning the address. wg-quick removes the link
        # after a later failure, but does not run PostDown along that error path.
        if ! ip link show "$iface" >/dev/null 2>&1 && nft list table inet satori_phone >/dev/null 2>&1; then
            nft delete table inet satori_phone
        fi
        fail 'Запуск wg-satori не удался. Подробности: journalctl -u wg-quick@wg-satori.'
    fi
fi
[[ $(wg show "$iface" listen-port) == "$port" && $(wg show "$iface" peers) == "$phone_key" ]] ||
    fail 'Активный туннель отличается от ожидаемого.'
systemctl enable "$unit"
ufw allow in on "$wan" to "$public_ip" port "$port" proto udp comment 'Satori iPhone VPN'
ufw allow in on "$iface" from "$phone_ip" to "$vpn_ip" port 18766 proto tcp comment 'Satori iPhone HTTPS'
show_status
