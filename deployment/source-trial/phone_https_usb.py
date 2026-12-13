# ruff: noqa: RUF001 - Russian operator messages.
"""Read TCP sequence lengths and acknowledgments for the enrolled HTTPS service via USB."""

import ipaddress
import re
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field

from phone_https_trace import contiguous_end, flow_tag

RVI = "/Library/Apple/usr/bin/rvictl"
PACKET = re.compile(r"\bIP6? (\S+) > (\S+): Flags \[([^]]+)\], (.*)")
SEQ = re.compile(r"\bseq (\d+)")
ACK = re.compile(r"\back (\d+)")
LENGTH = re.compile(r"\blength (\d+)")


@dataclass
class Flow:
    sequence: int
    ranges: set = field(default_factory=set)
    acknowledged: int = 0
    zero_window: bool = False


def record(line, servers, flows):
    packet = PACKET.search(line)
    if not packet:
        return
    source, dest, flags, fields = packet.groups()
    if dest in servers:
        outgoing, peer = True, source
    elif source in servers:
        outgoing, peer = False, dest
    else:
        return
    seq = SEQ.search(fields)
    if outgoing and "S" in flags and "." not in flags and seq and len(flows) < 128:
        number = int(seq[1])
        if peer not in flows or flows[peer].sequence != number:
            flows[peer] = Flow(number)
    flow = flows.get(peer)
    if flow is None:
        return
    base = flow.sequence + 1
    if outgoing and seq:
        length = LENGTH.search(fields)
        start = (int(seq[1]) + int("S" in flags) - base) % 2**32
        if length and int(length[1]) and start < 65536 and len(flow.ranges) < 256:
            flow.ranges.add((start, start + int(length[1])))
    if not outgoing:
        ack = ACK.search(fields)
        if ack:
            count = (int(ack[1]) - base) % 2**32
            if count < 2**31:
                flow.acknowledged = max(flow.acknowledged, count)
        flow.zero_window |= bool(re.search(r"\bwin 0\b", fields))


@contextmanager
def remote_interface(device):
    listing = subprocess.run([RVI, "-l"], capture_output=True, text=True)
    for line in (listing.stdout + listing.stderr).splitlines():
        if device.lower() in line.lower() and (match := re.search(r"\b(rvi\d+)\b", line)):
            yield match[1]
            return
    started = subprocess.run([RVI, "-s", device], text=True, capture_output=True)
    match = re.search(r"\[SUCCEEDED\] with interface (rvi\d+)\b", started.stdout + started.stderr)
    if not match:
        raise RuntimeError("Mac не открыл USB-интерфейс iPhone. Проверь кабель и разблокировку.")
    try:
        yield match[1]
    finally:
        if subprocess.run([RVI, "-x", device], capture_output=True).returncode:
            print("Mac не подтвердил закрытие USB-интерфейса.")


# Closing the private stdin pipe (including on owner process exit) ends the privileged capture.
CAPTURE = """
/usr/sbin/tcpdump -p -nn -K -S -l -t -s 512 -i "$1" "$2" </dev/null &
child=$!
trap 'kill -INT "$child" 2>/dev/null || :' EXIT HUP INT TERM
rc=0
IFS= read -r -t 150 line || rc=$?
kill -INT "$child" 2>/dev/null || :
wait "$child"
status=$?
if ((rc > 128)); then exit 124; fi
exit "$status"
"""


@contextmanager
def observe(device, ip, nonce):
    public = ipaddress.IPv4Address(ip)
    translated = ipaddress.IPv6Address(int(ipaddress.IPv6Address("64:ff9b::")) + int(public))
    servers = {f"{public}.443", f"{translated}.443", f"64:ff9b::{public}.443"}
    net_filter = f"tcp port 443 and (host {public} or host {translated})"
    print("Для USB-наблюдения Терминалу может понадобиться пароль этого Mac.", flush=True)
    subprocess.run(["/usr/bin/sudo", "-v"], check=True)
    with remote_interface(device) as interface:
        args = ["/usr/bin/sudo", "-n", "/bin/bash", "-c", CAPTURE, "usb", interface, net_filter]
        flows = {}
        ready = threading.Event()
        with subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        ) as capture:

            def consume():
                for line in capture.stdout:
                    if f"listening on {interface}," in line:
                        ready.set()
                    record(line, servers, flows)

            reader = threading.Thread(target=consume)
            reader.start()
            try:
                if not ready.wait(timeout=8):
                    raise RuntimeError("Захват на USB-интерфейсе не запустился.")
                yield
            finally:
                capture.stdin.close()
                reader.join()
            if capture.wait() not in (0, 130):
                raise RuntimeError("Захват на iPhone завершился с ошибкой.")
    if not flows:
        print("iPhone USB: начало прямого TCP-подключения к адресу Сатори не наблюдалось.")
    for flow in flows.values():
        sent = contiguous_end(flow.ranges)
        highest = max((stop for _, stop in flow.ranges), default=0)
        print(
            f"iPhone USB [{flow_tag(flow.sequence, nonce)}]: отправлено подряд={sent}, "
            f"конец последнего замеченного сегмента={highest}, "
            f"подтверждено по TCP={min(highest, flow.acknowledged)}, "
            f"нулевое окно сервера={'да' if flow.zero_window else 'нет'}."
        )
