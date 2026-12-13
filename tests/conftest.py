"""Shared fixtures: an isolated workstation sandbox, simulated hardware and real test clips."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fakes.tv import CLIENT_KEY, FakeTV

from lg_tv_automation import hdrmeta
from lg_tv_automation import tv as tv_module
from lg_tv_automation.config import load_config
from lg_tv_automation.dashboard import PlaybackUI
from lg_tv_automation.session import play_movie

FAKES = Path(__file__).parent / "fakes"


def mode(mode_id: str, refresh: float, width: int = 3840, height: int = 2160) -> dict:
    return {"id": mode_id, "name": f"{width}x{height}@{round(refresh)}", "refreshRate": refresh,
            "size": {"width": width, "height": height}}


TV_OUTPUT = {
    "name": "HDMI-A-3", "connected": True, "enabled": True, "currentModeId": "10",
    "hdr": False, "wcg": False, "vrrPolicy": 0,
    "modes": [mode("1", 60.0), mode("10", 119.88), mode("11", 100.0), mode("12", 59.94),
              mode("16", 23.976), mode("20", 60.0, 1920, 1080)],
}


@dataclass
class Sandbox:
    root: Path
    kscreen_state: Path

    def configure(self, tv_port: int, extra: str = "", settle: float = 0) -> None:
        (self.root / "config.toml").write_text(
            f'[tv]\nhost = "127.0.0.1"\nport = {tv_port}\ntls = false\nsettle = {settle}\n'
            f'[display]\noutput = "HDMI-A-3"\n{extra}')

    @property
    def output(self) -> dict:
        return json.loads(self.kscreen_state.read_text())["outputs"][0]

    def set_output(self, **fields) -> None:
        state = json.loads(self.kscreen_state.read_text())
        state["outputs"][0].update(fields)
        self.kscreen_state.write_text(json.dumps(state))

    def kscreen_changes(self) -> list[list[str]]:
        log = Path(str(self.kscreen_state) + ".log")
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [call for call in calls if call != ["-j"]]

    @property
    def runtime(self) -> Path:
        return self.root / "run"


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    for name in ("config", "run", "state", "mpv"):
        (tmp_path / name).mkdir(mode=0o700)
    (tmp_path / "config/lg-tv-automation").mkdir()
    (tmp_path / "config/lg-tv-automation/client-key").write_text(CLIENT_KEY + "\n")
    state = tmp_path / "kscreen.json"
    state.write_text(json.dumps({"outputs": [copy.deepcopy(TV_OUTPUT)]}))
    env = {
        "XDG_CONFIG_HOME": tmp_path / "config", "XDG_RUNTIME_DIR": tmp_path / "run",
        "XDG_STATE_HOME": tmp_path / "state", "LG_TV_CONFIG": tmp_path / "config.toml",
        "FAKE_KSCREEN_STATE": state, "MPV_HOME": tmp_path / "mpv",
        "PATH": f"{FAKES / 'bin'}:{FAKES / 'mpv-bin'}:{Path(sys.executable).parent}:/usr/bin:/bin",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.delenv("NO_COLOR", raising=False)
    # Keep failure-path tests fast; the real values only matter on real hardware.
    monkeypatch.setattr(tv_module, "VERIFY_TIMEOUT", .15)
    monkeypatch.setattr("lg_tv_automation.webos.CONNECT_RETRY_DELAY", 0)
    monkeypatch.setattr(tv_module, "SIGNAL_TIMEOUT", .3)
    monkeypatch.setattr("lg_tv_automation.guard.POLL_INTERVAL", .05)
    monkeypatch.setattr("lg_tv_automation.guard.QUIET", .1)
    # Never read this machine's real DRM connector; HDR sessions see KWin's usual empty infoframe.
    monkeypatch.setattr("lg_tv_automation.hdrmeta.OBSERVE_DELAY", 0)
    monkeypatch.setattr("lg_tv_automation.hdrmeta.read", lambda connector: hdrmeta.HdrInfoframe("PQ", 0, 0.0, 0, 0))
    return Sandbox(tmp_path, state)


CLIP_SPECS = {
    "sdr24.mkv": ["-r", "24", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-color_trc", "bt709"],
    "sdr25.mkv": ["-r", "25", "-c:v", "libx264", "-pix_fmt", "yuv420p"],
    # x265 ignores ffmpeg's -color_* flags: the PQ tags must go in its own params.
    "hdr.mkv": ["-r", "24000/1001", "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-x265-params",
                "log-level=none:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"],
    # Audio with cover art: no playable video stream.
    "audio.m4a": ["-f", "lavfi", "-i", "sine=d=1", "-map", "1:a", "-map", "0:v", "-c:a", "aac",
                  "-c:v", "png", "-frames:v", "1", "-disposition:v", "attached_pic"],
}


@pytest.fixture(scope="session")
def clips(pytestconfig: pytest.Config) -> dict[str, Path]:
    """Tiny real clips, generated once and cached in .pytest_cache."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    root = pytestconfig.cache.mkdir("clips-v1")
    clips = {}
    for name, args in CLIP_SPECS.items():
        target = root / name
        if not target.exists():
            partial = root / f"{os.getpid()}-{name}"  # Atomic rename: parallel workers may race.
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=1",
                            *args, str(partial)], check=True)
            partial.rename(target)
        clips[name.split(".")[0]] = target
    return clips


async def play(sandbox: Sandbox, tv: FakeTV, movie: Path, *, stop_after: float | None = None,
               mpv_args: tuple[str, ...] = (), extra_config: str = "", settle: float = 0) -> tuple[int, PlaybackUI]:
    """Run one in-process playback session against the simulated hardware."""
    sandbox.configure(tv.port, extra_config, settle)
    stop = asyncio.Event()
    if stop_after is not None:
        asyncio.get_running_loop().call_later(stop_after, stop.set)
    async with PlaybackUI(movie, dashboard=False) as ui:
        ui.result = await play_movie(movie, load_config(), ui, stop, list(mpv_args))
    return ui.result, ui


# The slowest tests (≥0.9 s: real terminals, real mpv, whole sessions with waits) start first, so that
# parallel workers overlap them instead of finishing on them; the suite's wall time then stays near its
# longest test plus worker start-up, whatever the test count.
SLOW_FIRST = ("test_dashboard_in_a_terminal", "test_real_mpv_headless", "test_hdr_playback_records",
              "test_mpv_hanging_after_playback", "test_guard_", "test_display_settings_lost",
              "test_command_plays_and_reports", "test_stop_during_playback", "test_unsettable_picture_mode")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    items.sort(key=lambda item: not item.name.startswith(SLOW_FIRST))
