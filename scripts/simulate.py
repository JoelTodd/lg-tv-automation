#!/usr/bin/env python3
"""Run lg-tv-play against simulated hardware: no TV, display or HDR changes.

    .venv/bin/python scripts/simulate.py MOVIE [--real-mpv] [--seconds N] [-- MPV-OPTIONS]

The simulated TV and KScreen state are printed afterwards. With --real-mpv the
movie really plays (in a window, on the current display settings); otherwise a
fake player "plays" for --seconds. The dashboard appears when run in a terminal.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from conftest import TV_OUTPUT  # noqa: E402
from fakes.tv import CLIENT_KEY, ThreadedTV  # noqa: E402


def main() -> int:
    argv = sys.argv[1:]
    passthrough = argv[argv.index("--"):] if "--" in argv else []
    argv = argv[:len(argv) - len(passthrough)]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("movie")
    parser.add_argument("--real-mpv", action="store_true")
    parser.add_argument("--seconds", type=float, default=8)
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="lg-tv-sim-") as tmp, ThreadedTV() as tv:
        root = Path(tmp)
        (root / "config/lg-tv-automation").mkdir(parents=True)
        (root / "config/lg-tv-automation/client-key").write_text(CLIENT_KEY)
        (root / "config.toml").write_text(
            f'[tv]\nhost = "127.0.0.1"\nport = {tv.port}\ntls = false\nsettle = 0.3\n'
            '[display]\noutput = "HDMI-A-3"\n')
        state = root / "kscreen.json"
        state.write_text(json.dumps({"outputs": [TV_OUTPUT]}))
        fakes = ROOT / "tests/fakes"
        path = f"{fakes / 'bin'}:{'' if args.real_mpv else str(fakes / 'mpv-bin') + ':'}{os.environ['PATH']}"
        env = {**os.environ, "PATH": path, "XDG_CONFIG_HOME": str(root / "config"),
               "XDG_RUNTIME_DIR": str(root), "XDG_STATE_HOME": str(root / "state"),
               "LG_TV_CONFIG": str(root / "config.toml"), "FAKE_KSCREEN_STATE": str(state),
               "FAKE_MPV_SECONDS": str(args.seconds)}
        result = subprocess.run([sys.executable, "-m", "lg_tv_automation", args.movie, *passthrough], env=env)
        print(f"\nexit {result.returncode}")
        print("KScreen changes:", *(line for line in Path(f"{state}.log").read_text().splitlines()
                                    if line != '["-j"]'), sep="\n  ")
        print(f"TV now: app={tv.app} label={tv.label!r} picture={tv.picture_mode} game={tv.game_features()}")
        print(f"TV requests: {len(tv.requests)}, Luna calls: {len(tv.luna_calls)}")
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
