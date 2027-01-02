# SPDX-License-Identifier: 0BSD
"""Loopback stand-in for rendezvous pairing. Delay frames in flight independently."""

import asyncio
import sys

from websockets.asyncio.server import serve


LIMIT = 24 << 20


async def forward(source, target, delay, stall):
    queue = asyncio.Queue()
    queued = 0
    loop = asyncio.get_running_loop()

    async def receive():
        nonlocal queued
        async for frame in source:
            queued += len(frame)
            if queued > LIMIT:
                await source.close(1013, "relay backpressure")
                break
            await queue.put((loop.time() + delay, frame))
        await queue.put(None)

    async def deliver():
        nonlocal queued, stall
        while item := await queue.get():
            due, frame = item
            # Delay just the first bulk burst to simulate a stalled downstream.
            paused = stall and len(frame) >= 65536
            if paused:
                due += stall
            await asyncio.sleep(max(0, due - loop.time()))
            if paused:
                print(queued, flush=True)
                stall = 0
            await target.send(frame)
            queued -= len(frame)

    async with asyncio.TaskGroup() as group:
        group.create_task(receive())
        group.create_task(deliver())


async def main(delay, stall):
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
            pumps = [asyncio.create_task(forward(a, b, delay, stall)) for a, b in [(ws, other), (other, ws)]]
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
    asyncio.run(main(float(sys.argv[1]), float(sys.argv[2]) if len(sys.argv) > 2 else 0))
