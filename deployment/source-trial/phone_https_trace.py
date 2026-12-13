# ruff: noqa: RUF001 - Russian operator messages.
"""Summarize TCP and the first TLS record without printing payload or peer identifiers."""

import hashlib
import socket
import struct
import sys


def segment_size(options):
    while options:
        kind = options[0]
        if kind == 0:
            break
        if kind == 1:
            options = options[1:]
            continue
        if len(options) < 2 or not 2 <= options[1] <= len(options):
            break
        if kind == 2 and options[1] == 4:
            return int.from_bytes(options[2:4], "big")
        options = options[options[1] :]
    return None


def flow_tag(seq, nonce):
    if not nonce:
        return ""
    return hashlib.sha256(nonce.encode("ascii") + struct.pack("!I", seq)).hexdigest()[:10]


def contiguous_end(ranges):
    end = 0
    for start, stop in sorted(ranges):
        if start > end:
            break
        end = max(end, stop)
    return end


def summarize(stream, public_ip, nonce=""):
    header = stream.read(24)
    byte_order = {b"\xd4\xc3\xb2\xa1": "<", b"\xa1\xb2\xc3\xd4": ">"}.get(header[:4])
    if not byte_order or len(header) != 24:
        raise ValueError("pcap header")
    link_type = struct.unpack_from(byte_order + "I", header, 20)[0]
    offset = {1: 14, 113: 16, 276: 20}.get(link_type)
    if offset is None:
        raise ValueError("pcap link type")
    services = {
        (socket.inet_aton(public_ip), 443): "443",
        (socket.inet_aton("127.0.0.1"), 18767): "Сатори",
    }
    flows = {}
    while raw := stream.read(16):
        seconds, micros, size, _ = struct.unpack(byte_order + "IIII", raw)
        now = seconds + micros / 1_000_000
        if size > 256:
            raise ValueError("pcap snapshot length")
        frame = stream.read(size)
        if len(frame) != size:
            raise ValueError("truncated pcap")
        ip = frame[offset:]
        if len(ip) < 20 or ip[0] >> 4 != 4 or ip[9] != 6:
            continue
        ihl = (ip[0] & 15) * 4
        tcp = ip[ihl:]
        if ihl < 20 or len(tcp) < 20:
            continue
        sport, dport, seq = struct.unpack_from("!HHI", tcp)
        source, dest = (ip[12:16], sport), (ip[16:20], dport)
        incoming = dest in services
        service, peer = (dest, source) if incoming else (source, dest)
        if service not in services:
            continue
        key = (service, peer)
        syn, ack = bool(tcp[13] & 2), bool(tcp[13] & 16)
        if incoming and syn and not ack and key not in flows and len(flows) < 128:
            flows[key] = {
                "port": services[service],
                "start": (seq + 1) % 2**32,
                "ranges": [],
                "hello": None,
                "reply": 0,
                "synack": False,
                "mss": None,
                "began": now,
                "closed": None,
                "tag": flow_tag(seq, nonce),
            }
        state = flows.get(key)
        if state is None:
            continue
        tcp_header = (tcp[12] >> 4) * 4
        length = struct.unpack_from("!H", ip, 2)[0] - ihl - tcp_header
        if tcp_header < 20 or length < 0:
            continue
        if tcp[13] & 5 and state["closed"] is None:
            side = "клиент" if incoming else "сервер"
            state["closed"] = f"{side}, через {now - state['began']:.1f} с"
        if incoming and length:
            start = (seq + int(syn) - state["start"]) % 2**32
            if start < 65536 and len(state["ranges"]) < 256:
                state["ranges"].append((start, start + length))
            first = tcp[tcp_header : tcp_header + min(6, length)]
            if start == 0 and len(first) == 6 and first[:2] == b"\x16\x03" and first[5] == 1:
                state["hello"] = 5 + int.from_bytes(first[3:5], "big")
        elif not incoming:
            state["synack"] |= syn and ack
            if syn and ack:
                state["mss"] = segment_size(tcp[20:tcp_header])
            state["reply"] += length
    for state in flows.values():
        yield (
            state["port"],
            state["synack"],
            contiguous_end(state["ranges"]),
            state["hello"],
            state["reply"],
            state["closed"],
            state["mss"],
            state["tag"],
        )


if __name__ == "__main__":
    try:
        rows = list(
            summarize(sys.stdin.buffer, sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
        )
    except (ValueError, struct.error):
        sys.exit("Не удалось прочитать заголовки TCP.")
    if not rows:
        print("Новых TCP-соединений не замечено.")
    for port, synack, received, hello, reply, closed, mss, tag in rows:
        label = f" [{tag}]" if tag else ""
        print(
            f"Порт {port}{label}: SYN-ACK={int(synack)}, байт подряд от клиента={received}, "
            f"первая запись ClientHello={hello or 'не распознана'}, "
            f"байт от сервера с повторами={reply}, закрыл={closed or 'не замечено'}, "
            f"MSS={mss or '—'}."
        )
