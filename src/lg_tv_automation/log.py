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
        write_line(sys.stderr, f"[lg-tv-play] {message}")


def write_line(stream, line: str) -> None:
    """Print, ignoring a closed terminal or pipe: losing output must never stop restoration."""
    try:
        print(line, file=stream, flush=True)
    except (OSError, ValueError):
        pass
