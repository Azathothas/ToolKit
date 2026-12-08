import http.client
import io
from queue import Empty, Queue
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from .consumer import RESPONSE_LIMIT, RUNTIME_NAME
from .rest_reads import (BEARER, ORIGIN, PROJECT, ROUTE_ELIGIBILITY, ROUTE_RUNTIMES,
                         ROUTE_SUBSCRIPTION, ReadFailure, Response, TransportFault)


_HOST = urlsplit(ORIGIN).hostname
_TLS_SERVER_AUTH = '1.3.6.1.5.5.7.3.1'
_ROUTE_NAMES = {ROUTE_SUBSCRIPTION, ROUTE_ELIGIBILITY, ROUTE_RUNTIMES}
_ALLOWED_HEADERS = {'Authorization', 'Accept', 'X-Goog-User-Project'}
_HEADER_AND_FRAMING_ALLOWANCE = 131_072


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ReadFailure('read_deadline', 7)
    return remaining


def _windows_roots():
    if not hasattr(ssl, 'enum_certificates'):
        raise ReadFailure('read_tls_unverified', 6)
    try:
        roots = [ssl.DER_cert_to_PEM_cert(cert) for cert, encoding, usages in ssl.enum_certificates('ROOT')
                 if encoding == 'x509_asn' and (usages is True or _TLS_SERVER_AUTH in usages)]
        if not roots:
            raise ReadFailure('read_tls_unverified', 6)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=''.join(roots))
        return context
    except (ValueError, OSError, TypeError):
        raise ReadFailure('read_tls_unverified', 6) from None


def _addresses(host, deadline):
    result = Queue(maxsize=1)

    def resolve():
        try:
            result.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except OSError:
            result.put(None)

    threading.Thread(target=resolve, daemon=True, name='gc-profile-dns').start()
    try:
        addresses = result.get(timeout=_remaining(deadline))
    except Empty:
        raise ReadFailure('read_deadline', 7) from None
    if not addresses:
        raise TransportFault()
    return addresses


def _connect(host, deadline):
    _remaining(deadline)
    for family, kind, protocol, _, address in _addresses(host, deadline):
        remaining = _remaining(deadline)
        channel = socket.socket(family, kind, protocol)
        try:
            channel.settimeout(remaining)
            channel.connect(address)
        except OSError:
            channel.close()
        except BaseException:
            channel.close()
            raise
        else:
            return channel
    _remaining(deadline)
    raise TransportFault()


def _message(path, headers):
    if path not in _ROUTE_NAMES and not (
            isinstance(path, str) and path.startswith('/v1beta/') and RUNTIME_NAME.fullmatch(path[8:])):
        raise ReadFailure('invalid_runtime_name', 2)
    if set(headers) - _ALLOWED_HEADERS or headers.get('Accept') != 'application/json':
        raise ReadFailure('read_not_authorized', 3)
    auth = headers.get('Authorization')
    if not isinstance(auth, str) or not auth.startswith('Bearer ') or not BEARER.fullmatch(auth[7:]):
        raise ReadFailure('read_not_authorized', 3)
    if len(auth) > 8199:
        raise ReadFailure('read_not_authorized', 3)
    if 'X-Goog-User-Project' in headers:
        quota = headers['X-Goog-User-Project']
        if not isinstance(quota, str) or not PROJECT.fullmatch(quota):
            raise ReadFailure('read_not_authorized', 3)
    lines = [f'GET {path} HTTP/1.1', f'Host: {_HOST}', 'Connection: close', 'Accept-Encoding: identity']
    lines.extend(f'{key}: {value}' for key, value in headers.items())
    return ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii')


class _TimedInput(io.RawIOBase):
    def __init__(self, channel, deadline, limit):
        super().__init__()
        self._channel = channel
        self._deadline = deadline
        self._remaining_bytes = limit + _HEADER_AND_FRAMING_ALLOWANCE

    def readable(self):
        return True

    def readinto(self, buffer):
        if self._remaining_bytes <= 0:
            raise ReadFailure('invalid_provider_response', 6)
        self._channel.settimeout(_remaining(self._deadline))
        n = self._channel.recv_into(memoryview(buffer)[:self._remaining_bytes])
        self._remaining_bytes -= n
        return n

    def makefile(self, mode):
        if mode != 'rb':
            raise ValueError('Unsupported HTTP response stream mode.')
        return io.BufferedReader(self)


def _response(channel, deadline, method, limit):
    source = _TimedInput(channel, deadline, limit)
    with http.client.HTTPResponse(source, method=method) as response:
        response.begin()
        delays = response.headers.get_all('Retry-After', [])
        headers = {'Retry-After': delays[0]} if len(delays) == 1 else {}
        if response.status != 200:
            return Response(response.status, headers, b'')
        lengths = response.headers.get_all('Content-Length', [])
        transfers = response.headers.get_all('Transfer-Encoding', [])
        encodings = response.headers.get_all('Content-Encoding', [])
        if (len(lengths) > 1 or lengths and transfers or len(transfers) > 1
                or transfers and transfers[0].lower() != 'chunked' or len(encodings) > 1
                or encodings and encodings[0].lower() != 'identity'):
            raise ReadFailure('invalid_provider_response', 6)
        length = None
        if lengths:
            raw_length = lengths[0]
            if not raw_length.isascii() or not raw_length.isdecimal() or len(raw_length) > 7:
                raise ReadFailure('invalid_provider_response', 6)
            length = int(raw_length)
            if length > limit:
                raise ReadFailure('invalid_provider_response', 6)
        body = response.read(limit + 1)
        if len(body) > limit or length is not None and len(body) != length:
            raise ReadFailure('invalid_provider_response', 6)
        _remaining(deadline)
        return Response(response.status, headers, body)


def _send(context, host, method, message, deadline, limit):
    try:
        with _connect(host, deadline) as channel:
            channel.settimeout(_remaining(deadline))
            with context.wrap_socket(channel, server_hostname=host, suppress_ragged_eofs=False) as secure:
                secure.settimeout(_remaining(deadline))
                secure.sendall(message)
                return _response(secure, deadline, method, limit)
    except ssl.SSLCertVerificationError:
        raise ReadFailure('read_tls_unverified', 6) from None
    except (ssl.SSLEOFError, http.client.RemoteDisconnected, TimeoutError):
        _remaining(deadline)
        raise TransportFault() from None
    except (ssl.SSLError, http.client.HTTPException, ValueError):
        raise ReadFailure('invalid_provider_response', 6) from None
    except OSError:
        _remaining(deadline)
        raise TransportFault() from None


class GoogleReadTransport:
    def __init__(self):
        self._context = _windows_roots()

    def get(self, path, headers, deadline):
        message = _message(path, headers)
        return _send(self._context, _HOST, 'GET', message, deadline, RESPONSE_LIMIT)
