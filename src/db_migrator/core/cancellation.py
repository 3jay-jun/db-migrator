from __future__ import annotations

from threading import Event


class CancellationToken:
    def __init__(self) -> None:
        self._requested = Event()

    def request(self) -> None:
        self._requested.set()

    def check(self) -> None:
        if self._requested.is_set():
            raise KeyboardInterrupt("Operation cancelled by user.")


def check_cancellation(token: CancellationToken | None) -> None:
    if token is not None:
        token.check()
