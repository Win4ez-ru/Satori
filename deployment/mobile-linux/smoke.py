"""Probe the service lifecycle on an empty temporary profile, without an account."""

import argparse
import asyncio
import json
import os
import signal
import socket
import sys
import tempfile
from pathlib import Path

import satori_service as service


async def probe(args):
    with tempfile.TemporaryDirectory(prefix="satori-service-") as tmp:
        root = Path(tmp).resolve()
        params = argparse.Namespace(
            profile=root / "fresh",
            repository=args.repository,
            control=root / "control.sock",
            bind="127.0.0.1",
            port=0,
            timezone="Europe/Moscow",
        )
        await service.init_empty(params)
        results = []

        async def once():
            ready = asyncio.Event()
            queue = asyncio.Queue()

            async def inherited_channel(path, accept, stop):
                ready.set()
                while not stop.is_set():
                    pair = await queue.get()
                    if pair is None:
                        break
                    reader, writer = await asyncio.open_connection(sock=pair)
                    accept(reader, writer)
                await stop.wait()

            if args.socketpair:
                service.wait_control = inherited_channel
            task = asyncio.create_task(service.run(params))
            try:
                async with asyncio.timeout(15):
                    while not (ready.is_set() if args.socketpair else params.control.exists()):
                        if task.done():
                            task.result()
                        await asyncio.sleep(0.02)

                async def command(name):
                    if args.socketpair:
                        client, server = socket.socketpair()
                        client.setblocking(False)
                        server.setblocking(False)
                        await queue.put(server)
                        reader, writer = await asyncio.open_connection(sock=client)
                    else:
                        reader, writer = await asyncio.open_unix_connection(path=params.control)
                    writer.write((json.dumps({"operation": name}) + "\n").encode())
                    await writer.drain()
                    response = json.loads(await asyncio.wait_for(reader.readline(), 6))
                    writer.close()
                    await writer.wait_closed()
                    return response

                endpoint = await command("endpoint")
                assert endpoint["endpoint"].startswith("https://127.0.0.1:")
                assert len(endpoint["sha256"]) == 64
                assert len((await command("sessions"))["sessions"]) == 1
                assert (await command("pair"))["code"]
                assert (await command("pair-calendar")) == {"error": "operator_request_rejected"}
                assert not task.done()
                results.append("pass")
            finally:
                os.kill(os.getpid(), signal.SIGTERM)
                if args.socketpair:
                    await queue.put(None)
                await asyncio.wait_for(task, 10)
            assert not params.control.exists()

        await once()
        await once()
        return {
            "fresh": results[0],
            "restart": results[1],
            "control": "anonymous Unix socketpair" if args.socketpair else "filesystem Unix socket",
            "credentials": False,
            "model": False,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--socketpair", action="store_true")
    options = parser.parse_args()
    sys.path.insert(0, str(options.repository / "src"))
    os.environ.pop("CREDENTIALS_DIRECTORY", None)
    print(json.dumps(asyncio.run(probe(options))))
