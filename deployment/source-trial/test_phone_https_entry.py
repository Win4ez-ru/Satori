import asyncio
from contextlib import suppress

from phone_https_entry import handle


def test_entry_accepts_only_the_enrolled_origin_and_preserves_stream():
    async def exercise():
        connections = []

        async def origin(reader, writer):
            connections.append(await reader.readexactly(8))
            writer.write(b"back")
            await writer.drain()
            writer.close()

        async with await asyncio.start_server(origin, "127.0.0.1", 0) as backend:
            target = backend.sockets[0].getsockname()[1]

            async def accept(reader, writer):
                with suppress(asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                    await handle(reader, writer, target)

            async with await asyncio.start_server(accept, "127.0.0.1", 0, limit=4096) as listener:
                port = listener.sockets[0].getsockname()[1]

                async def request(header):
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    try:
                        writer.write(header)
                        await writer.drain()
                        return await asyncio.wait_for(reader.read(), 2)
                    finally:
                        writer.close()
                        await writer.wait_closed()

                for line in [
                    b"GET /",
                    b"CONNECT 192.0.2.11:443",
                    b"CONNECT 127.0.0.1:22",
                    b"CONNECT 192.0.2.10:22",
                    b"CONNECT other.example:443",
                ]:
                    assert b"403 Forbidden" in await request(line + b" HTTP/1.1\r\n\r\n")
                head = b"CONNECT satori.invalid:443 HTTP/1.1\r\n"
                assert b"403 Forbidden" in await request(head + b"Content-Length: 1\r\n\r\nx")
                assert await request(head + b"X: " + b"a" * 5000 + b"\r\n\r\n") == b""
                assert connections == []
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(head + b"Host: satori.invalid:443\r\n\r\ntestdata")
                await writer.drain()
                assert (
                    await reader.readuntil(b"\r\n\r\n")
                    == b"HTTP/1.1 200 Connection Established\r\n\r\n"
                )
                assert await asyncio.wait_for(reader.readexactly(4), 2) == b"back"
                writer.close()
                await writer.wait_closed()
                assert connections == [b"testdata"]

    asyncio.run(exercise())
