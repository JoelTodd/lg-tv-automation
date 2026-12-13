#!/usr/bin/env python3
"""Real-hardware check: play short generated clips through lg-tv-play, then --doctor.

    .venv/bin/python scripts/live-check.py [--seconds 4] [sdr24 sdr25 hdr ...]

This switches the real TV and display (HDR, refresh rate, picture modes) and
restores them after each clip. Clips are 4K test patterns with a quiet tone,
generated once into ~/.cache/lg-tv-automation/clips and played muted. Prints
one line per clip: time to first frame and total time including restoration.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

CACHE = Path.home() / ".cache/lg-tv-automation/clips"
SOURCE = ["-f", "lavfi", "-i", "testsrc2=s=3840x2160:d=10", "-f", "lavfi", "-i", "sine=f=440:d=10"]
CLIPS = {
    "sdr24": ["-r", "24000/1001", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"],
    "sdr25": ["-r", "25", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"],
    "hdr": ["-r", "24000/1001", "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
            "-x265-params", "log-level=none:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"
                            ":master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"],
}


def clip(name: str) -> Path:
    path = CACHE / f"{name}.mkv"
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        print(f"generating {path} …", flush=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", *SOURCE, *CLIPS[name], "-c:a", "aac", str(path)], check=True)
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=4)
    parser.add_argument("clips", nargs="*", choices=list(CLIPS), default=list(CLIPS))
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
