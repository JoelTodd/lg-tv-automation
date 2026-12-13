#!/usr/bin/env python3
"""Put the real display and TV into a movie state and leave them there, for menu checks.

    .venv/bin/python scripts/movie-state.py sdr|sdr25|hdr
    .venv/bin/python -m lg_tv_automation.remote ...      # inspect the TV menus
    .venv/bin/lg-tv-play --restore                       # back to the desktop

Nothing plays, so the remote commands (which share lg-tv-play's lock) work.
The session state file stays behind until --restore, as after a crash.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from lg_tv_automation.config import load_config
from lg_tv_automation.dashboard import PlaybackUI
from lg_tv_automation.session import Workstation, session_lock

STATES = {"sdr": (False, 23.976), "sdr25": (False, 25.0), "hdr": (True, 23.976)}


async def main(hdr: bool, fps: float) -> None:
    station = Workstation(load_config(), PlaybackUI(Path("movie-state"), dashboard=False))
    with session_lock():
        await station.connect()
        await station.prepare_display(hdr=hdr, fps=fps)
        await station.prepare_tv(hdr=hdr)
        await station.client.close()
    print("Movie state held. Restore with: lg-tv-play --restore")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("state", choices=STATES)
    asyncio.run(main(*STATES[parser.parse_args().state]))
