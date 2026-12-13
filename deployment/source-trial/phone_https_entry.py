"""A single HTTP CONNECT destination. TLS and all application authorization stay in Satori."""

import asyncio
import socket


async def copy_stream(source, target):
    while data := await source.read(16_384):
        target.write(data)
        await target.drain()
    if target.can_write_eof():
        target.write_eof()


async def handle(reader, writer, upstream_port=18767):
    upstream = None
    try:
        async with asyncio.timeout(6):
            header = await reader.readuntil(b"\r\n\r\n")
            lines = header[:-4].split(b"\r\n")
            if (
                len(header) > 4096
                or lines[0] != b"CONNECT satori.invalid:443 HTTP/1.1"
                or any(line[:1] in (b" ", b"\t") or b":" not in line for line in lines[1:])
                or any(
                    line.lower().startswith((b"transfer-encoding:", b"content-length:"))
                    for line in lines[1:]
                )
            ):
                writer.write(
                    b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                return
            incoming, upstream = await asyncio.open_connection("127.0.0.1", upstream_port)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        async with asyncio.timeout(65), asyncio.TaskGroup() as group:
            group.create_task(copy_stream(reader, upstream))
            group.create_task(copy_stream(incoming, writer))
    finally:
        if upstream is not None:
            upstream.close()
        writer.close()


async def serve():
    # Accept=yes and StandardInput=socket pass exactly one accepted stream as fd 0.
    reader, writer = await asyncio.open_connection(sock=socket.socket(fileno=0), limit=4096)
    await handle(reader, writer)


if __name__ == "__main__":
    asyncio.run(serve())
