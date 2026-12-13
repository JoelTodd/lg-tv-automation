"""One logging function whose output the dashboard can capture."""

from __future__ import annotations

import sys
from collections.abc import Callable
from contextvars import ContextVar

log_sink: ContextVar[Callable[[str], None] | None] = ContextVar("log_sink", default=None)


def log(message: str) -> None:
    sink = log_sink.get()
    if sink is not None:
        sink(message)
    else:
        print(f"[lg-tv-play] {message}", file=sys.stderr, flush=True)
