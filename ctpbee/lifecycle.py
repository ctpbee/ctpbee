"""Portable console shutdown; Windows uses signal.signal, not loop handlers."""
import signal
import threading
import asyncio
from contextlib import contextmanager


_registrations = set()
_previous = {}
_requested = False


def _handle_signal(signum, frame):
    global _requested
    # Python handlers can interrupt code while it owns a non-reentrant lock.
    # Only touch the latch here: no Event.set, callbacks, locks or loop APIs.
    if _requested:
        raise KeyboardInterrupt
    _requested = True


def _restore_handlers():
    global _requested
    for signum, previous in _previous.items():
        if signal.getsignal(signum) is _handle_signal:
            signal.signal(signum, previous)
    _previous.clear()
    _requested = False


class _ConsoleRegistration:
    def __init__(self, request_stop, enabled):
        self.request_stop = request_stop
        self.enabled = enabled
        self.dispatched = False

    def poll(self):
        """Dispatch once from ordinary runner code, never from the handler."""
        if self.enabled and _requested and not self.dispatched:
            self.dispatched = True
            self.request_stop()

    async def watch(self):
        while True:
            self.poll()
            await asyncio.sleep(0.05)


@contextmanager
def console_shutdown(request_stop):
    """Share process handlers across main-thread runners, in any exit order.

    The yielded registration must be polled (or watched asynchronously).
    Only the first registration installs handlers and the last restores them.
    A single signal requests all registered runners to stop.
    """
    enabled = threading.current_thread() is threading.main_thread()
    registration = _ConsoleRegistration(request_stop, enabled)
    if not enabled:
        yield registration
        return
    try:
        if not _registrations:
            for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
                signum = getattr(signal, name, None)
                if signum is not None:
                    _previous[signum] = signal.getsignal(signum)
                    signal.signal(signum, _handle_signal)
        _registrations.add(registration)
        yield registration
    finally:
        registration.enabled = False
        _registrations.discard(registration)
        if not _registrations:
            _restore_handlers()
