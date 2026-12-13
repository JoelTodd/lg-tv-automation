"""Dashboard frames and the exit report, rendered to text without a terminal."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from lg_tv_automation.dashboard import PlaybackUI
from lg_tv_automation.media import MediaInfo
from lg_tv_automation.render import cell_width, dashboard, plain, wrap
from lg_tv_automation.spectrum import BANDS, SIZE, analyse


def playing_ui() -> PlaybackUI:
    ui = PlaybackUI(Path("/films/A Very Long Film Title (2026) 2160p.mkv"), dashboard=False)
    ui.media = MediaInfo(ui.movie, 3840, 2160, 25.0, "HDR10")
    ui.display_note = "100 Hz for 25 fps"
    for phase in ("Connecting", "Preparing display", "Preparing TV", "Playback"):
        ui.phase_times.append((ui.phase, .5))
        ui.phase = phase
    ui.setup_seconds = 2.0
    for name, value in {"time-pos": 3725.0, "duration": 7200.0, "pause": False, "video-params/w": 3840,
                        "video-params/h": 2160, "container-fps": 25.0, "estimated-display-fps": 100.0}.items():
        ui.property_change({"name": name, "data": value})
    ui.update_spectrum([i / BANDS for i in range(BANDS)], time.monotonic())
    return ui


@pytest.mark.parametrize("size", [(80, 24), (40, 10)])  # Typical, and the smallest supported.
def test_frames_fit_the_terminal(size):
    columns, lines = size
    rows = dashboard(playing_ui(), columns, lines, time.monotonic())
    assert len(rows) <= lines
    assert all(sum(map(cell_width, plain(row))) <= columns for row in rows)


def test_playing_frame_content():
    text = "\n".join(dashboard(playing_ui(), 80, 24, time.monotonic()))
    assert "▶ Playing" in text and "1:02:05 / 2:00:00" in text and "51.7%" in text
    assert "3840 × 2160  HDR10" in text and "100.000 Hz measured (matched)" in text
    assert "AUDIO SPECTRUM" in text and "█" in text


def test_setup_frame_lists_steps():
    ui = PlaybackUI(Path("movie.mkv"), dashboard=False)
    ui.phase_times.append(("Reading media", .1))
    ui.phase = "Connecting"
    text = "\n".join(dashboard(ui, 80, 24, time.monotonic()))
    assert "PREPARING" in text and "Step 2 of 4" in text and "· Reading media" in text and "› Connecting" in text


def test_notices_are_deduplicated_and_classified():
    ui = PlaybackUI(Path("movie.mkv"), dashboard=False)
    for _ in range(3):
        ui.notice("[vo/gpu-next] Something failed")
    ui.notice("[ffmpeg/demuxer] mov: UDTA parsing failed retrying raw")
    assert [(e.level, e.repeats) for e in ui.events] == [("ERROR", 3), ("WARN", 1)]
    assert ui.events[1].recoverable_metadata


def test_exit_report():
    ui = playing_ui()
    ui.result, ui.player_exit, ui.end_reason, ui.ready_seconds = 0, 0, "eof", 2.4
    report = "\n".join(ui.summary(time.monotonic()))
    assert "Closed · A Very Long Film Title" in report
    assert "First frame" in report and "Last position: 1:02:05 / 2:00:00" in report
    assert "3840 × 2160 · 25.000 fps · HDR10 · 100 Hz for 25 fps" in report


def test_wrap_respects_wide_characters():
    assert all(sum(map(cell_width, line)) <= 10 for line in wrap("映画 " * 10, 10))


def test_spectrum_finds_a_tone():
    import numpy as np
    t = np.arange(SIZE) / 24000
    tone = (np.sin(2 * np.pi * 1000 * t) * 16000).astype("<i2").tobytes()
    bands = analyse(tone)
    assert len(bands) == BANDS and max(bands) > .8
    assert bands.index(max(bands)) in range(12, 17)  # 1 kHz sits in the upper-middle bands.
    assert max(analyse(bytes(SIZE * 2))) == 0
