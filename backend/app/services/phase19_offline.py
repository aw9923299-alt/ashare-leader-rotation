"""Prevent outgoing network access in Phase 19 read requests."""

from contextlib import contextmanager
from contextvars import ContextVar
import sys

_scopes = ContextVar("phase19_offline_scopes", default=())


def _audit(event, _args):
    scopes = _scopes.get()
    if scopes and event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"):
        for state in scopes:
            state["market_http_requests"] += 1
        raise RuntimeError("Phase 19 read path forbids network access")


sys.addaudithook(_audit)


@contextmanager
def forbid_http():
    state = {"market_http_requests": 0}
    token = _scopes.set((*_scopes.get(), state))
    try:
        yield state
    finally:
        _scopes.reset(token)
