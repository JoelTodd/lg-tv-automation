#!/usr/bin/env python3
"""Run lg-tv-play with every TV request, display call and TV step timestamped on stderr.

    .venv/bin/python scripts/trace.py MOVIE [-- mpv options]
    .venv/bin/python scripts/trace.py --restore

Use it to see where setup and restore time goes on the real hardware.
"""

from __future__ import annotations

import functools
import inspect
import sys
import time

from lg_tv_automation import cli, display, tv, webos

T0 = time.monotonic()


def stamp(message: str) -> None:
    print(f"{time.monotonic() - T0:7.3f} {message}", file=sys.stderr, flush=True)


def trace(cls: type, name: str, *, args: bool = True) -> None:
    original = getattr(cls, name)

    def describe(call_args: tuple) -> str:
        return str(call_args[1:])[:110] if args else ""

    if inspect.iscoroutinefunction(original):
        @functools.wraps(original)
        async def wrapper(*call_args, **kwargs):
            started = time.monotonic()
            try:
                return await original(*call_args, **kwargs)
            finally:
                stamp(f"  {time.monotonic() - started:6.3f}s {name} {describe(call_args)}")
    else:
        @functools.wraps(original)
        def wrapper(*call_args, **kwargs):
            started = time.monotonic()
            try:
                return original(*call_args, **kwargs)
            finally:
                stamp(f"  {time.monotonic() - started:6.3f}s {name} {describe(call_args)}")
    setattr(cls, name, wrapper)


for method in ("connect", "request", "luna"):
    trace(webos.WebOSClient, method)
for method in ("capture", "apply"):
    trace(display.Display, method)
for method in ("classify_input", "set_game_features", "await_renegotiation", "set_picture_mode",
               "set_tru_motion", "ensure_signal", "apply"):
    trace(tv.TvController, method, args=False)

if __name__ == "__main__":
    sys.argv[0] = "lg-tv-play"
    raise SystemExit(cli.main())
