"""lg-tv-play: watch a local movie on the LG TV with the right picture settings."""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from pathlib import Path

from .config import load_config
from .dashboard import PlaybackUI
from .doctor import run_doctor
from .log import log
from .session import play_movie, restore_desktop

USAGE = """\
lg-tv-play MOVIE [-- MPV-OPTIONS...]
       lg-tv-play --doctor
       lg-tv-play --restore"""

EPILOG = """\
MOVIE is a video file, or a directory whose largest video is played.
Options after `--` go to mpv for this run, e.g. `-- --start=1:02:00 --sid=2`.

--doctor checks tools, config, display, EDID override, TV and session state
without changing anything. --restore puts the display and TV back to the
desktop profile (after a crash, or if anything looks wrong)."""


def parse(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    mpv_args: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, mpv_args = argv[:split], argv[split + 1:]
    parser = argparse.ArgumentParser(prog="lg-tv-play", usage=USAGE, epilog=EPILOG,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("movie", nargs="?", type=Path, help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--doctor", action="store_true", help="read-only health check")
    mode.add_argument("--restore", action="store_true", help="restore the desktop display/TV profile")
    args = parser.parse_args(argv)
    if (args.movie is None) == (not (args.doctor or args.restore)):
        parser.error("give a MOVIE, or one of --doctor / --restore")
    if mpv_args and args.movie is None:
        parser.error("mpv options need a MOVIE")
    return args, mpv_args


async def run(args: argparse.Namespace, mpv_args: list[str]) -> int:
    if args.doctor:
        return await run_doctor()
    try:
        config = load_config()
    except RuntimeError as err:
        log(str(err))
        return 1

    stop = asyncio.Event()

    def on_signal() -> None:
        if stop.is_set():
            log("Restoring the desktop; please wait.")
        else:
            stop.set()

    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(number, on_signal)
    try:
        if args.restore:
            async with PlaybackUI(Path("Desktop restore"), dashboard=False) as ui:
                ui.result = await restore_desktop(config, ui)
                return ui.result
        async with PlaybackUI(args.movie) as ui:
            try:
                ui.result = await play_movie(args.movie, config, ui, stop, mpv_args)
            except (OSError, RuntimeError) as err:  # Raised before anything was changed.
                log(str(err))
                ui.result = 1
            return ui.result
    finally:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            loop.remove_signal_handler(number)


def main(argv: list[str] | None = None) -> None:
    args, mpv_args = parse(sys.argv[1:] if argv is None else argv)
    raise SystemExit(asyncio.run(run(args, mpv_args)))
