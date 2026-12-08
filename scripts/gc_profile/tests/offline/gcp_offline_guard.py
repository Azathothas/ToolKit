"""The tests' offline guard: no name lookup and no connection to anything but this machine.

tests/conftest.py installs it in the pytest process (per test, through
monkeypatch) and puts this directory on PYTHONPATH, where sitecustomize.py
installs it in every Python a test starts: launcher children, stand-ins, the
`colab` pass-through, supervisors. A code path a test forgot to fake fails
with an OSError naming the host, never as a lookup or a request to Google,
Colab or Tailscale.
"""

import ipaddress
import socket

LOOPBACK_NAMES = {None, "", "localhost", "localhost.localdomain", "ip6-localhost"}
_REAL = {}


def is_local(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if host in LOOPBACK_NAMES:
        return True
    if not isinstance(host, str):
        return False
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _refuse(host, error=OSError):
    raise error(f"tests are offline: {host!r} is not this machine")


def _address_host(address):
    return address[0] if isinstance(address, tuple) and address else None


def replacements() -> dict:
    """{(owner, name): guarded function}, built on the real ones (remembered the first time)."""
    if not _REAL:
        _REAL.update(getaddrinfo=socket.getaddrinfo, gethostbyname=socket.gethostbyname,
                     gethostbyname_ex=socket.gethostbyname_ex, create_connection=socket.create_connection,
                     connect=socket.socket.connect, connect_ex=socket.socket.connect_ex)

    def getaddrinfo(host, *args, **kwargs):
        if not is_local(host):
            _refuse(host, socket.gaierror)
        return _REAL["getaddrinfo"](host, *args, **kwargs)

    def gethostbyname(host):
        if not is_local(host):
            _refuse(host, socket.gaierror)
        return _REAL["gethostbyname"](host)

    def gethostbyname_ex(host):
        if not is_local(host):
            _refuse(host, socket.gaierror)
        return _REAL["gethostbyname_ex"](host)

    def create_connection(address, *args, **kwargs):
        if not is_local(_address_host(address)):
            _refuse(_address_host(address), ConnectionRefusedError)
        return _REAL["create_connection"](address, *args, **kwargs)

    def _inet(sock) -> bool:
        return sock.family in (socket.AF_INET, socket.AF_INET6)

    def connect(self, address):
        if _inet(self) and not is_local(_address_host(address)):
            _refuse(_address_host(address), ConnectionRefusedError)
        return _REAL["connect"](self, address)

    def connect_ex(self, address):
        if _inet(self) and not is_local(_address_host(address)):
            _refuse(_address_host(address), ConnectionRefusedError)
        return _REAL["connect_ex"](self, address)

    return {(socket, "getaddrinfo"): getaddrinfo, (socket, "gethostbyname"): gethostbyname,
            (socket, "gethostbyname_ex"): gethostbyname_ex, (socket, "create_connection"): create_connection,
            (socket.socket, "connect"): connect, (socket.socket, "connect_ex"): connect_ex}


def install() -> None:
    """For good, in this process (a child Python's sitecustomize)."""
    for (owner, name), function in replacements().items():
        setattr(owner, name, function)
