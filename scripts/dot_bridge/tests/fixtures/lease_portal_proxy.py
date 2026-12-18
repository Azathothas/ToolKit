"""Local fixture for the baked WebSocket server in the isolated Linux namespace."""

import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from websockets.sync.client import connect

with connect(
    "ws://127.0.0.1:" + sys.argv[1] + "/ws",
    proxy=None,
    origin="https://fixture.chatgpt.site",
    additional_headers={"X-Dot-Lease-Token": os.environ["DBRELAY_LEASE_TOKEN"]},
    compression=None,
    close_timeout=1,
) as ws:

    def upload():
        try:
            while data := os.read(0, 64 * 1024):
                ws.send(data)
        finally:
            ws.close()

    threading.Thread(target=upload, daemon=True).start()
    for data in ws:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
