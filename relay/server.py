"""Connection-level protection for the HTTP server.

The web framework only sees complete requests, so a client that connects and
then says nothing (or sends its request one byte a minute) is invisible to it
while still holding a connection slot. This protocol closes such connections
and caps how many one address may hold, which stops a single machine on the
network from starving the relay.
"""

from __future__ import annotations

import asyncio
import asyncio.constants
from collections import Counter
from typing import Any

from uvicorn.protocols.http.h11_impl import H11Protocol

#: Seconds a client gets to send one complete request (head and body).
REQUEST_HEAD_TIMEOUT_S = 10.0
#: Seconds a client gets to finish the TLS handshake (asyncio's default is 60).
TLS_HANDSHAKE_TIMEOUT_S = 10.0


def shorten_tls_handshake() -> None:
    """A socket that connects and never completes TLS is dropped quickly."""
    asyncio.constants.SSL_HANDSHAKE_TIMEOUT = TLS_HANDSHAKE_TIMEOUT_S


_open_by_address: Counter[str] = Counter()
_limit_per_address = 16


def set_connection_limit(per_address: int) -> None:
    global _limit_per_address
    _limit_per_address = per_address


class GuardedProtocol(H11Protocol):
    """uvicorn's HTTP/1.1 protocol with a head deadline and a per-address cap."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._address = ""
        self._head_timer: asyncio.TimerHandle | None = None

    def connection_made(self, transport: Any) -> None:
        super().connection_made(transport)
        self._address = self.client[0] if self.client else "unknown"
        _open_by_address[self._address] += 1
        if _open_by_address[self._address] > _limit_per_address:
            transport.abort()  # not close(): a TLS goodbye would wait on a silent peer
            return
        self._arm()

    def connection_lost(self, exc: Exception | None) -> None:
        self._disarm()
        if self._address:
            _open_by_address[self._address] -= 1
            if _open_by_address[self._address] <= 0:
                del _open_by_address[self._address]
            self._address = ""
        super().connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        super().data_received(data)
        if self._request_complete():
            self._disarm()  # the whole request arrived; the app now owns the timing
        elif self._head_timer is None:
            self._arm()  # a request is trickling in: start the clock

    def _request_complete(self) -> bool:
        """True while a fully received request is being answered."""
        cycle = self.cycle
        return cycle is not None and not cycle.response_complete and not cycle.more_body

    def _arm(self) -> None:
        self._disarm()
        self._head_timer = self.loop.call_later(REQUEST_HEAD_TIMEOUT_S, self._expire)

    def _disarm(self) -> None:
        if self._head_timer is not None:
            self._head_timer.cancel()
            self._head_timer = None

    def _expire(self) -> None:
        self._head_timer = None
        if not self._request_complete() and self.transport is not None and not self.transport.is_closing():
            self.transport.abort()
