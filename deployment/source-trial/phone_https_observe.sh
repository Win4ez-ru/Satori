# Invoked by the HTTPS master over the owner's pinned admin SSH connection.
set -euo pipefail
export LC_ALL=C
[[ $(id -u) == 0 && $(hostname) == "$1" ]] || exit 1
ip=$2
[[ $(cat /etc/satori-phone-https/address) == "$ip" ]] || { echo 'Проверь адрес HTTPS на VPS.'; exit 1; }
for unit in satori-phone-https.socket satori-source-trial.service; do
    systemctl is-active --quiet "$unit" || { echo "Остановлена служба $unit"; exit 1; }
done
command -v tcpdump >/dev/null || { echo 'На VPS недоступен tcpdump.'; exit 1; }
ss -H -4 -ltn 'sport = :18767' | awk '$4=="127.0.0.1:18767" {found=1} END {exit !found}' ||
    { echo 'Сатори сейчас не слушает внутренний порт HTTPS.'; exit 1; }

python3 -I -B - "$ip" <<'PROBE'
import socket, ssl, sys
ip = sys.argv[1]
ctx = ssl.create_default_context(cafile="/etc/satori-phone-https/server.pem")
ctx.minimum_version = ssl.TLSVersion.TLSv1_3
try:
    with socket.create_connection((ip, 443), timeout=5) as tcp:
        with ctx.wrap_socket(tcp, server_hostname=ip) as tls:
            tls.sendall(b"GET /v1/status HTTP/1.0\r\n\r\n")
            tls.recv(1)
except ssl.SSLError as exc:
    if exc.reason != "TLSV13_ALERT_CERTIFICATE_REQUIRED":
        sys.exit("Контроль на VPS: ошибка TLS " + str(exc.reason))
else:
    sys.exit("Контроль на VPS: ожидаемый запрос клиентского сертификата не подтверждён.")
print("Контроль на VPS: публичный вход ответил и запросил сертификат.")
PROBE

echo 'После строки listening on any нажми «Проверить HTTPS» один раз. Наблюдаю 35 секунд.'
filter="ip and tcp and ((host $ip and port 443) or (host 127.0.0.1 and port 18767))"
# Forward only the bounded header snapshots to the in-memory local summarizer.
set +e
timeout -s INT 35 tcpdump -p -nn -U -s 128 -i any -w - "$filter" | python3 -I -B -c "$3" "$ip" "${4:-}"
rc=("${PIPESTATUS[@]}")
set -e
[[ ( ${rc[0]} == 124 || ${rc[0]} == 0 ) && ${rc[1]} == 0 ]] || { echo 'Наблюдение прервалось.'; exit 1; }
