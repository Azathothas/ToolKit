from pathlib import Path
from queue import Queue
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OPENSSL = shutil.which('openssl')


@unittest.skipUnless(OPENSSL, 'local openssl required to generate disposable TLS fixture')
class WireFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix='gc-tls-', dir=ROOT)
        cls.addClassCleanup(cls.scratch.cleanup)
        directory = Path(cls.scratch.name)
        cls.cert = directory / 'fixture.crt'
        key = directory / 'fixture-key.pem'
        config = directory / 'openssl-fixture.cnf'
        config.write_text('[req]\ndistinguished_name=subject\n[subject]\nCN=colaboratory.googleapis.com\n',
                          encoding='ascii')
        p = subprocess.run([OPENSSL, 'req', '-config', str(config), '-x509', '-newkey', 'rsa:2048',
                            '-nodes', '-days', '1', '-subj', '/CN=colaboratory.googleapis.com', '-addext',
                            'subjectAltName=DNS:colaboratory.googleapis.com', '-keyout', str(key),
                            '-out', str(cls.cert)], cwd=directory, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=15)
        if p.returncode != 0:
            raise RuntimeError('Could not create disposable TLS fixture.')
        cls.server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server_tls.load_cert_chain(str(cls.cert), str(key))

    def setUp(self):
        from gcprofile import rest_tls
        from gcprofile.rest_reads import ReadAuthorization, Reader, ReadFailure
        self.wire = rest_tls
        self.Reader = Reader
        self.Failure = ReadFailure
        self.auth = ReadAuthorization('synthetic-token', frozenset({
            'https://www.googleapis.com/auth/colaboratory.readonly'}))

    def peer(self, payload, *, stall=False, trust=True):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        listener.settimeout(3)
        port = listener.getsockname()[1]
        requests = Queue()
        release = threading.Event()

        def serve():
            with listener:
                try:
                    raw, _ = listener.accept()
                except OSError:
                    return
                with raw:
                    raw.settimeout(3)
                    try:
                        with self.server_tls.wrap_socket(raw, server_side=True) as channel:
                            request = b''
                            while b'\r\n\r\n' not in request:
                                data = channel.recv(4096)
                                if not data:
                                    return
                                request += data
                            requests.put(request)
                            channel.sendall(payload)
                            if stall:
                                release.wait(3)
                    except OSError:
                        return

        worker = threading.Thread(target=serve)
        worker.start()
        self.addCleanup(worker.join, 4)
        self.addCleanup(release.set)
        self.addCleanup(listener.close)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if trust:
            context.load_verify_locations(cafile=str(self.cert))
        methods = self.wire
        with patch.object(methods, '_windows_roots', return_value=context):
            transport = methods.GoogleReadTransport()
        resolver = patch.object(methods, '_addresses', return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('127.0.0.1', port))])
        resolver.start()
        self.addCleanup(resolver.stop)
        return transport, requests

    def test_tls_wire_has_fixed_authority_no_proxy_and_exact_get(self):
        body = b'{"name":"subscription","tier":"SUBSCRIPTION_TIER_FREE"}'
        transport, requests = self.peer(b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(body)).encode()
                                        + b'\r\n\r\n' + body)
        with patch.dict('os.environ', {'HTTPS_PROXY': 'http://127.0.0.1:1'}):
            self.assertEqual(self.Reader(self.auth, transport).subscription()['tier'], 'free')
        request = requests.get_nowait()
        self.assertTrue(request.startswith(b'GET /v1beta/subscription HTTP/1.1\r\n'))
        self.assertIn(b'\r\nHost: colaboratory.googleapis.com\r\n', request)
        self.assertIn(b'\r\nAuthorization: Bearer synthetic-token\r\n', request)
        self.assertNotIn(b'Proxy-Authorization', request)

    def test_rejects_unknown_certificate_before_bearer_dispatch(self):
        transport, requests = self.peer(b'', trust=False)
        with self.assertRaises(self.Failure) as failure:
            self.Reader(self.auth, transport).subscription()
        self.assertEqual(failure.exception.code, 'read_tls_unverified')
        self.assertTrue(requests.empty())

    def test_stalled_body_cannot_outlive_deadline(self):
        transport, requests = self.peer(b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npartial', stall=True)
        start = time.monotonic()
        with self.assertRaises(self.Failure) as failure:
            self.Reader(self.auth, transport, timeout=0.8).subscription()
        self.assertEqual(failure.exception.code, 'read_deadline')
        self.assertLess(time.monotonic() - start, 2)
        self.assertFalse(requests.empty())

    def test_oversized_content_length_does_not_wait_for_body(self):
        transport, _ = self.peer(b'HTTP/1.1 200 OK\r\nContent-Length: 1048577\r\n\r\n', stall=True)
        with self.assertRaises(self.Failure) as failure:
            self.Reader(self.auth, transport, timeout=2).subscription()
        self.assertEqual(failure.exception.code, 'invalid_provider_response')

    def test_transport_rejects_non_read_path_before_any_dns(self):
        methods = self.wire
        with patch.object(methods, '_windows_roots', return_value=None), patch.object(methods, '_addresses') as dns:
            transport = methods.GoogleReadTransport()
            with self.assertRaises(self.Failure):
                transport.get('/mcp', {}, time.monotonic() + 5)
            dns.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
