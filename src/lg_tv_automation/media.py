"""Find the movie file and read what playback preparation needs from ffprobe."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

VIDEO_EXTENSIONS = frozenset({
    ".avi", ".flv", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg",
    ".mts", ".mxf", ".ts", ".webm", ".wmv",
})
HDR_TRANSFERS = {"smpte2084": "HDR10", "arib-std-b67": "HLG"}
HDR_SIDE_DATA = {"mastering display metadata", "content light level metadata"}


@dataclass(frozen=True)
class MediaInfo:
    path: Path
    width: int | None
    height: int | None
    fps: float | None
    format: str  # "SDR", "HDR10", "HLG" or "Dolby Vision"

    @property
    def hdr(self) -> bool:
        return self.format != "SDR"


def resolve_movie(path: Path) -> Path:
    """Accept a file, or a directory whose largest video file is the movie."""
    path = path.expanduser().resolve()
    if path.is_dir():
        videos = [p for p in path.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS]
        if not videos:
            raise RuntimeError(f"No video file found in {path}.")
        path = max(videos, key=lambda p: (p.stat().st_size, p.name.lower()))
    if not path.is_file():
        raise RuntimeError(f"Movie file not found: {path}")
    return path


def _frame_rate(stream: dict[str, Any]) -> float | None:
    for key in ("avg_frame_rate", "r_frame_rate"):
        try:
            rate = Fraction(str(stream.get(key, "")))
        except (ValueError, ZeroDivisionError):
            continue
        if 1 <= rate <= 500:
            return float(rate)
    return None


def classify(stream: dict[str, Any]) -> str:
    """Name the stream's dynamic range. Explicit transfer metadata wins over heuristics."""
    side = {str(item.get("side_data_type", "")).lower()
            for item in stream.get("side_data_list") or [] if isinstance(item, dict)}
    transfer = str(stream.get("color_transfer") or "").lower()
    if any(kind.startswith("dovi configuration") for kind in side):
        # Profile 5 has no HDR10 base layer and reports no PQ transfer; mpv
        # maps its RPU to PQ, so the display path must be HDR either way.
        return "Dolby Vision"
    if transfer in HDR_TRANSFERS:
        return HDR_TRANSFERS[transfer]
    if transfer and transfer not in {"unknown", "unspecified"}:
        return "SDR"
    if HDR_SIDE_DATA & side:
        return "HDR10"
    primaries, pix_fmt = str(stream.get("color_primaries") or ""), str(stream.get("pix_fmt") or "")
    if primaries.lower() == "bt2020" and any(depth in pix_fmt for depth in ("10", "12", "16")):
        return "HDR10"
    return "SDR"


def probe(path: Path) -> MediaInfo:
    """Read the first real video stream (``V`` excludes cover art and thumbnails)."""
    try:
        result = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "V:0", "-of", "json", "-show_entries",
            "stream=width,height,avg_frame_rate,r_frame_rate,color_transfer,color_primaries,pix_fmt"
            ":stream_side_data=side_data_type", str(path),
        ], capture_output=True, text=True, timeout=10, check=True)
        streams = json.loads(result.stdout).get("streams")
        if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
            raise ValueError("no video stream found")
    except FileNotFoundError:
        raise RuntimeError("ffprobe is not installed.") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ffprobe timed out reading {path.name}.") from None
    except subprocess.CalledProcessError as err:
        raise RuntimeError(f"Cannot read {path.name}: {err.stderr.strip() or 'ffprobe failed'}") from None
    except (ValueError, AttributeError) as err:
        raise RuntimeError(f"Cannot determine the video format of {path.name}: {err}") from None
    stream = streams[0]
    size = [value if isinstance(value, int) and value > 0 else None
            for value in (stream.get("width"), stream.get("height"))]
    return MediaInfo(path, size[0], size[1], _frame_rate(stream), classify(stream))
