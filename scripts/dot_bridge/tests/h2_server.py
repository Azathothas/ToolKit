# SPDX-License-Identifier: 0BSD
"""A small HTTP/2 server for tests, in the process of the test or, started as a program, in its own."""

import socket
import sys
import threading

import h2.config
import h2.connection
import h2.events


class Server:
    """Answers at once, `/slow` after a second, `/never` not at all, and `/stream` with one byte and no end."""

    def __init__(self):
        self.connections = 0
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=256)
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self.serve, args=(sock,), daemon=True).start()

    def serve(self, sock):
        conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
        lock, paths = threading.Lock(), {}

        def answer(stream, end=True):
            with lock:
                conn.send_headers(stream, [(":status", "200")])
                conn.send_data(stream, b"ok", end_stream=end)
                sock.sendall(conn.data_to_send())

        try:
            conn.initiate_connection()
            sock.sendall(conn.data_to_send())
            while data := sock.recv(65536):
                ended = []
                with lock:
                    for event in conn.receive_data(data):
                        if isinstance(event, h2.events.RequestReceived):
                            paths[event.stream_id] = dict(event.headers)[b":path"].decode()
                        elif isinstance(event, h2.events.DataReceived):
                            conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                        elif isinstance(event, h2.events.StreamEnded):
                            ended.append(event.stream_id)
                    sock.sendall(conn.data_to_send())
                for stream in ended:
                    if paths[stream] == "/slow":
                        threading.Timer(1, answer, (stream,)).start()
                    elif paths[stream] != "/never":
                        answer(stream, end=paths[stream] != "/stream")
        except (OSError, h2.exceptions.ProtocolError):
            pass
        finally:
            sock.close()


if __name__ == "__main__":
    print(Server().url, flush=True)
    sys.stdin.read()
