# ruff: noqa: RUF001 - Russian operator messages.
import io
import socket
import struct

import pytest
from phone_https_trace import contiguous_end, flow_tag, summarize
from phone_https_usb import record


@pytest.mark.parametrize(("link", "offset"), [(1, 14), (113, 16), (276, 20)])
@pytest.mark.parametrize(("second", "contiguous"), [(False, 80), (True, 205)])
def test_first_record_length_uses_contiguous_bytes_and_ignores_retransmits(
    link, offset, second, contiguous
):
    ip = "203.0.113.4"
    pcap = bytearray(struct.pack("<IHHIIII", 0xA1B2C3D4, 2, 4, 0, 0, 128, link))

    def packet(seq, flags, size=0, prefix=b"", incoming=True):
        options = b"\x02\x04\x04\xb0" if flags == 18 else b""
        source, dest = ("192.0.2.5", ip) if incoming else (ip, "192.0.2.5")
        ports = (12345, 443) if incoming else (443, 12345)
        inet = struct.pack(
            "!BBHHHBBH4s4s",
            0x45,
            0,
            40 + len(options) + size,
            0,
            0,
            64,
            6,
            0,
            socket.inet_aton(source),
            socket.inet_aton(dest),
        )
        tcp = (
            struct.pack("!HHIIBBHHH", *ports, seq, 0, 80 + 4 * len(options), flags, 8192, 0, 0)
            + options
        )
        wire = bytes(offset) + inet + tcp + prefix.ljust(size, b"\0")
        pcap.extend(struct.pack("<IIII", 1, 0, min(128, len(wire)), len(wire)) + wire[:128])

    packet(99, 2)
    packet(900, 18, incoming=False)
    packet(100, 24, 80, b"\x16\x03\x01\x00\xc8\x01")
    packet(100, 24, 80, b"\x16\x03\x01\x00\xc8\x01")
    packet(280, 24, 25)
    if second:
        packet(180, 24, 100)
    packet(901, 25, 45, incoming=False)
    assert list(summarize(io.BytesIO(pcap), ip)) == [
        ("443", True, contiguous, 205, 45, "сервер, через 0.0 с", 1200, "")
    ]


def test_phone_trace_separates_sent_bytes_acknowledgments_and_repeats():
    servers = {"203.0.113.4.443"}
    client, server = "192.0.2.5.12345", "203.0.113.4.443"
    flows = {}
    for source, destination, details in [
        (client, server, "Flags [SEW], seq 100, win 65535, length 0"),
        (server, client, "Flags [S.], seq 20, ack 101, win 65535, length 0"),
        (client, server, "Flags [.], seq 101:1449, ack 21, win 1024, length 1348"),
        (server, client, "Flags [.], ack 1449, win 1024, length 0"),
        (client, server, "Flags [P.], seq 1449:1601, ack 21, win 1024, length 152"),
        (client, server, "Flags [P.], seq 1449:1601, ack 21, win 1024, length 152"),
    ]:
        record(f"IP {source} > {destination}: {details}", servers, flows)
    flow = flows[client]
    assert contiguous_end(flow.ranges) == 1500
    assert flow.acknowledged == 1348
    assert not flow.zero_window
    assert flow_tag(flow.sequence, "run1") != flow_tag(flow.sequence, "run2")
    record(f"IP {server} > {client}: Flags [.], ack 1449, win 0, length 0", servers, flows)
    assert flow.zero_window
