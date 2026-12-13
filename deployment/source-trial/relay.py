"""One private request; no input or provider response enters SSH command arguments."""

import socket
import sys


def main():
    data = sys.stdin.buffer.readline(32769)
    if not data.endswith(b"\n") or len(data) > 32768:
        return 1
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(65)
        client.connect("/run/satori-source-trial.sock")
        client.sendall(data)
        with client.makefile("rb") as reader:
            result = reader.readline(32769)
        if not result.endswith(b"\n") or len(result) > 32768:
            return 1
        sys.stdout.buffer.write(result)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError:
        sys.exit("Satori test service is unavailable")
