# SPDX-License-Identifier: 0BSD
"""One call for each HTTP/2 connection. The HTTP library shares a connection between threads without a lock:
encode/httpcore pull request 1118, encode/httpx issues 3566 and 3895."""

import socket
import ssl
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import h2.config
import h2.connection
import h2.events
import httpcore
import httpx
import pytest
from conftest import write_auth_json
from test_fix_f import finish_batch, server, tool
from test_qa_blind_fixes import make_bundle
from test_worker_plane import FakeAsb

from dot_bridge import asb, rpc_log, runtime_env
from dot_bridge.auth import AuthManager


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


@pytest.fixture
def lab():
    remote = Server()
    # Without TLS the client must be told that the server speaks HTTP/2. The limits are those of the bridge.
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=200)
    plain = httpx.Client(http1=False, http2=True, base_url=remote.url, timeout=10, trust_env=False, limits=limits)
    with rpc_log.configure_client(plain) as client:
        yield remote, client
    remote.listener.close()


def one(client, path="/", **kwargs):
    try:
        return client.post(path, content=b"x", **kwargs).text
    except Exception as exc:  # noqa: BLE001 - the test names each failure
        return type(exc).__name__


def parallel(client, calls, threads=16):
    with ThreadPoolExecutor(threads) as executor:
        return list(executor.map(lambda number: one(client, f"/{number}"), range(calls)))


def test_forced_thread_switches_break_no_call(lab):
    _, client = lab
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        assert set(parallel(client, 1500)) == {"ok"}
    finally:
        sys.setswitchinterval(interval)


def test_a_thread_switch_after_the_stream_id_breaks_no_call(lab, monkeypatch):
    _, client = lab
    take = h2.connection.H2Connection.get_next_available_stream_id

    def slow(self):
        number = take(self)
        time.sleep(0.005)
        return number

    monkeypatch.setattr(h2.connection.H2Connection, "get_next_available_stream_id", slow)
    assert set(parallel(client, 96)) == {"ok"}


def test_a_call_that_times_out_ends_no_other_call(lab):
    _, client = lab
    one(client)
    with ThreadPoolExecutor(2) as executor:
        slow = executor.submit(one, client, "/slow")
        never = executor.submit(one, client, "/never", timeout=0.3)
        assert (never.result(), slow.result()) == ("ReadTimeout", "ok")


def test_silent_streams_hold_up_no_short_call(lab):
    remote, client = lab
    streams = [client.stream("POST", "/stream", content=b"x") for _ in range(10)]
    bodies = [stream.__enter__().iter_raw() for stream in streams]
    try:
        assert {next(body) for body in bodies} == {b"ok"} and remote.connections == 10
        start = time.monotonic()
        assert set(parallel(client, 48)) == {"ok"}
        assert time.monotonic() - start < 3
    finally:
        for stream in streams:
            stream.__exit__(None, None, None)


def test_connections_are_used_again_but_never_after_an_unread_answer(lab):
    remote, client = lab
    assert {one(client) for _ in range(20)} == {"ok"} and remote.connections == 1
    assert set(parallel(client, 48, 48)) == {"ok"}
    warm = remote.connections
    assert warm <= 48 and set(parallel(client, 48, warm)) == {"ok"} and remote.connections == warm
    with client.stream("POST", "/stream", content=b"x") as response:
        assert response.status_code == 200
    pool = client._transport.inner._pool
    assert one(client) == "ok" and len(pool.connections) == warm - 1
    assert not any(connection._spent for connection in pool.connections)


def test_a_lost_connection_retires_the_idle_ones_beside_it(lab):
    """A network change ends all of them. Only one call may pay for it."""
    remote, client = lab
    assert set(parallel(client, 8, 8)) == {"ok"}
    pool = client._transport.inner._pool
    warm = len(pool.connections)
    for connection in pool.connections:
        connection._inner._connection._network_stream._sock.shutdown(socket.SHUT_RDWR)
    assert warm > 1 and [one(client) == "ok" for _ in range(4)] == [False, True, True, True]


def test_a_connection_that_the_pool_gives_up_serves_no_call(lab):
    _, client = lab
    assert one(client) == "ok"
    [connection] = client._transport.inner._pool.connections
    connection._inner._connection._expire_at = 0
    assert connection.has_expired() and not connection.is_available()
    with pytest.raises(httpcore.ConnectionNotAvailable):
        connection.handle_request(Mock())


def test_the_client_of_the_bridge_has_room_for_parallel_workers():
    with runtime_env.make_httpx_client() as client:
        pool = client._transport.inner._pool
        assert (pool._max_connections, pool._max_keepalive_connections) == (200, 200)
        assert type(pool.create_connection(httpx.URL("https://x.test").host)).__name__ == "OneCall"


@pytest.mark.parametrize(
    "fault,evidence",
    [
        (KeyError(3), "unknown"),
        (RuntimeError("deque mutated during iteration"), "unknown"),
        (httpx.LocalProtocolError("3 is lower than 5"), "unknown"),
        (httpx.WriteError("broken pipe"), "unknown"),
        (httpx.ReadError("reset"), "unknown"),
        (httpx.ConnectError("refused"), "rejected"),
        (httpx.PoolTimeout("no free connection"), "rejected"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else value,
)
def test_a_transport_fault_counts_as_unsent_only_with_proof(tmp_path, monkeypatch, fault, evidence):
    """A submission goes out once. Only a call that never had a connection counts as not sent."""
    write_auth_json(tmp_path)
    send = Mock(side_effect=fault)
    client = asb.AsbClient(AuthManager(tmp_path), http_client=httpx.Client(transport=httpx.MockTransport(send)))
    expected = asb.AsbRpcError if isinstance(fault, httpx.TransportError) else type(fault)
    with pytest.raises(expected) as caught:
        client.unary(asb.RPC_METHODS["ADD_USER_MESSAGE"], {"threadId": "t"})
    assert send.call_count == 1 and asb.submission_evidence(caught.value) == evidence

    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    fake = FakeAsb()
    fake.add_error = caught.value
    d = server(tmp_path / "team", make_bundle(fake)) if (tmp_path / "team").mkdir() is None else None
    submit = Mock(side_effect=fake.add_user_message)
    fake.add_user_message = submit
    try:
        tool(d, "spawn", name="job", prompt="work")
        finish_batch(d, "job")
        result = tool(d, "result", name="job", turn=1, verbose=True)["structuredContent"]
        assert result["status"] == "failed" and result["submission"] == evidence
        assert result["retry_safe"] is (evidence == "rejected")
        assert submit.call_count == 1 or evidence == "rejected"
    finally:
        d.close()


def test_the_tls_settings_of_a_client_are_written_once(monkeypatch):
    """The library writes the protocol list for each connection, while other handshakes read it."""
    writes = []
    real = ssl.SSLContext.set_alpn_protocols
    monkeypatch.setattr(
        ssl.SSLContext, "set_alpn_protocols", lambda self, names: writes.append(names) or real(self, names)
    )
    with runtime_env.make_httpx_client() as client:
        context = client._transport.inner._pool._ssl_context
        for _ in range(3):
            context.set_alpn_protocols(["http/1.1", "h2"])
        hello = ssl.MemoryBIO()
        with pytest.raises(ssl.SSLWantReadError):
            context.wrap_bio(ssl.MemoryBIO(), hello, server_hostname="x.test").do_handshake()
        assert writes == [["http/1.1", "h2"]] and b"\x08http/1.1\x02h2" in hello.read()
