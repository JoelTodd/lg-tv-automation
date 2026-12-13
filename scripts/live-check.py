#!/usr/bin/env python3
"""Real-hardware check: play the test card through lg-tv-play, then --doctor.

    .venv/bin/python scripts/live-check.py [--seconds 4] [sdr24 sdr25 hdr hlg ...]

This switches the real TV and display (HDR, refresh rate, picture modes) and
restores them after each clip. The clips are the 4K test card (scripts/testcard.py),
generated once into ~/.cache/lg-tv-automation/testcard and played muted. Prints
one line per clip: time to first frame and total time including restoration.
Watch a whole one with: lg-tv-play ~/.cache/lg-tv-automation/testcard/hdr.mkv
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

CACHE = Path.home() / ".cache/lg-tv-automation/testcard"
TESTCARD = Path(__file__).with_name("testcard.py")
CLIPS = {"sdr24": ("sdr", "24000/1001"), "sdr25": ("sdr", "25"), "hdr": ("hdr", "24000/1001"),
         "hlg": ("hlg", "24000/1001")}
DEFAULT = ["sdr24", "sdr25", "hdr"]


def clip(name: str) -> Path:
    path = CACHE / f"{name}.mkv"
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        print(f"generating {path} …", flush=True)
        fmt, fps = CLIPS[name]
        # The test card draws with the system python's cairo/Pango, not the venv's packages.
        system_python = Path(sys.base_prefix) / "bin/python3"
        subprocess.run([str(system_python), str(TESTCARD), fmt, "--fps", fps, "-o", str(path)], check=True)
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=4)
    parser.add_argument("clips", nargs="*", choices=list(CLIPS), default=DEFAULT)
    args = parser.parse_args()
    command = [str(Path(sys.executable).with_name("lg-tv-play"))]
    failures = 0
    for name in args.clips:
        path = clip(name)
        started = time.monotonic()
        done = subprocess.run([*command, str(path), "--", f"--length={args.seconds}", "--mute=yes"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        total = time.monotonic() - started
        first = re.search(r"Playing ([\d.]+)s after launch", done.stderr)
        problems = [line for line in done.stderr.splitlines() if re.search(r"fail|error|degraded", line, re.I)]
        ok = done.returncode == 0 and first is not None
        failures += not ok
        print(f"{name:6} {'ok' if ok else f'FAILED (exit {done.returncode})':18} "
              f"first frame {first.group(1) if first else '—':>5}s   total {total:5.1f}s", flush=True)
        for line in problems:
            print("       " + line.strip())
        if not ok:
            print(done.stderr[-3000:])
    print()
    failures += subprocess.run([*command, "--doctor"]).returncode != 0
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
