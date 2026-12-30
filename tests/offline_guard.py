"""Machine-enforced offline guarantee for QA test modules.

The providers suite is offline *by construction* (fake transports, fake
clients).  This helper adds a second, mechanical layer: while installed it
makes any attempt to create an IPv4/IPv6 socket (or ``create_connection``)
fail loudly, so a test that accidentally reaches for the network is caught
instead of silently passing against a live service.

Unix-domain sockets stay allowed — asyncio's self-pipe/socketpair machinery
needs them and never touches the internet.

Usage in a test module::

    from tests import offline_guard

    @pytest.fixture(autouse=True)
    def _block_network(monkeypatch):
        offline_guard.install(monkeypatch)
"""

from __future__ import annotations

import socket

__all__ = ["install", "NetworkAttempted"]


class NetworkAttempted(AssertionError):
    """Raised when a guarded test tries to open a real network socket."""


_BLOCKED_FAMILIES = (socket.AF_INET, socket.AF_INET6)


def install(monkeypatch) -> None:
    """Patch ``socket.socket`` / ``socket.create_connection`` for the test.

    Restores automatically when ``monkeypatch`` tears down.
    """
    real_socket = socket.socket

    def guarded_socket(family=-1, type=socket.SOCK_STREAM, proto=0, *args, **kwargs):
        effective = socket.AF_INET if family in (-1, None) else family
        if effective in _BLOCKED_FAMILIES:
            raise NetworkAttempted(
                f"offline test attempted an Internet socket (family={effective!r})"
            )
        return real_socket(family, type, proto, *args, **kwargs)

    def guarded_create_connection(*args, **kwargs):
        raise NetworkAttempted(
            f"offline test attempted socket.create_connection({args!r})"
        )

    monkeypatch.setattr(socket, "socket", guarded_socket)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
