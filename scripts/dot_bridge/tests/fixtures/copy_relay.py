# SPDX-License-Identifier: 0BSD
"""Loopback stand-in for rendezvous pairing. Delay frames in flight independently."""

import asyncio
import sys

from websockets.asyncio.server import serve


async def forward(source, target, delay):
    queue = asyncio.Queue(32)
    loop = asyncio.get_running_loop()

    async def receive():
        async for frame in source:
            await queue.put((loop.time() + delay, frame))
        await queue.put(None)

    async def deliver():
        while item := await queue.get():
            due, frame = item
            await asyncio.sleep(max(0, due - loop.time()))
            await target.send(frame)

    async with asyncio.TaskGroup() as group:
        group.create_task(receive())
        group.create_task(deliver())


async def main(delay):
    pending = asyncio.Queue()

    async def handle(ws):
        role = ws.request.path.split("/")[2]
        if ws.request.headers.get("X-DBR-Token") != role:
            return
        if role == "c":
            future = asyncio.get_running_loop().create_future()
            await pending.put((ws, future))
            await future
            return
        other, future = await pending.get()
        try:
            await other.send("go")
            await ws.send("paired")
            pumps = [asyncio.create_task(forward(a, b, delay)) for a, b in [(ws, other), (other, ws)]]
            done, rest = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for task in rest:
                task.cancel()
            await asyncio.gather(*done, *rest, return_exceptions=True)
        finally:
            future.set_result(None)

    async with serve(handle, "127.0.0.1", 0, compression=None) as server:
        print(server.sockets[0].getsockname()[1], flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1])))
