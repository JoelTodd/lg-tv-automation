"""One playback session: prepare the display and TV, run mpv, restore the desktop.

Cancellation model: SIGINT/SIGTERM set ``stop`` instead of cancelling tasks.
Preparation checks it between steps (an in-flight TV/display command always
completes), playback stops mpv when it is set, and restoration always runs to
completion under its own deadlines. Only SIGKILL or power loss skips it, and a
state file lets the next run (or ``--restore``) recover the original mode.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import hdrmeta, player
from .config import Config, client_key_path, runtime_dir
from .dashboard import PlaybackUI
from .display import Display, DisplayState, Output, desktop_state, movie_state
from .guard import Pause, PlaybackGuard, Targets
from .log import log
from .media import probe, resolve_movie
from .tv import TvController
from .webos import WebOSClient

TV_PROFILE_TIMEOUT = 90.0


class Interrupted(Exception):
    pass


@contextmanager
def session_lock() -> Iterator[None]:
    """One session at a time controls the TV and display (shared with the remote transport)."""
    with (runtime_dir() / "lg-tv-play.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another lg-tv-play or maintenance session is controlling the TV.") from None
        yield


# --- Crash-recovery state -------------------------------------------------

def state_path() -> Path:
    return runtime_dir() / "lg-tv-play.state.json"


def save_baseline(output: str, baseline: DisplayState) -> None:
    path = state_path()
    path.write_text(json.dumps({"output": output, "baseline": baseline.to_json(), "pid": os.getpid()}))


def load_baseline(output: str) -> DisplayState | None:
    try:
        data = json.loads(state_path().read_text())
        return DisplayState.from_json(data["baseline"]) if data.get("output") == output else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def clear_baseline() -> None:
    state_path().unlink(missing_ok=True)


# --- Hardware lifecycle ---------------------------------------------------

class Workstation:
    """The display and TV, remembering what has been changed so it can be put back."""

    def __init__(self, config: Config, ui: PlaybackUI):
        self.config, self.ui = config, ui
        self.display = Display(config.display.output)
        self.client = WebOSClient(config.tv.host, client_key_path(), port=config.tv.port, tls=config.tv.tls)
        self.tv = TvController(self.client, config.tv.input, settle=config.tv.settle)
        self.output: Output | None = None
        self.baseline: DisplayState | None = None
        self.target: DisplayState | None = None
        self.display_touched = self.tv_touched = False

    async def connect(self) -> None:
        self.ui.set_phase("Connecting")
        output, connected = await asyncio.gather(
            asyncio.to_thread(self.display.capture), self.client.connect(), return_exceptions=True)
        errors = [str(item) for item in (output, connected) if isinstance(item, BaseException)]
        if errors:
            raise RuntimeError("; ".join(errors))
        self.output = output
        saved = load_baseline(output.name)
        if saved is not None and saved != output.state:
            log("Found an unrestored earlier session; its original display state will be restored.")
        self.baseline = saved or output.state

    async def prepare_display(self, *, hdr: bool, fps: float | None) -> None:
        assert self.output is not None and self.baseline is not None
        self.ui.set_phase("Preparing display")
        target = movie_state(self.output, hdr=hdr, fps=fps, match_refresh=self.config.display.match_refresh)
        if target.mode_id != self.output.state.mode_id and fps:
            mode = next(m for m in self.output.modes if m.id == target.mode_id)
            self.ui.display_note = f"{mode.refresh:.0f} Hz for {fps:g} fps"
        save_baseline(self.output.name, self.baseline)
        self.display_touched, self.target = True, target
        await asyncio.to_thread(self.display.apply, target)

    async def confirm_display(self, target: DisplayState) -> None:
        """After the TV's HDMI renegotiation (a hotplug for KWin), make sure the output is back as ``target``."""
        if await asyncio.to_thread(self.display.apply, target):
            log("The display lost its settings while the TV renegotiated HDMI; reapplied them.")

    async def prepare_tv(self, *, hdr: bool) -> None:
        self.ui.set_phase("Preparing TV")
        self.tv_touched = True
        async with asyncio.timeout(TV_PROFILE_TIMEOUT):
            result = await self.tv.apply(self.config.movie_profile(hdr=hdr))
        if result.errors:
            raise RuntimeError("TV preparation failed: " + "; ".join(result.errors))
        if result.warnings:
            log("Playback continues with a degraded TV profile: " + "; ".join(result.warnings))
        if self.target is not None:
            await self.confirm_display(self.target)

    async def restore(self) -> list[str]:
        """Put back everything touched; never raises. Returns the failures."""
        failures: list[str] = []
        if self.display_touched and self.baseline is not None:
            self.ui.set_phase("Restoring display")
            try:
                await asyncio.to_thread(self.display.apply, desktop_state(self.baseline, hdr=self.config.desktop.hdr))
            except Exception as err:
                failures.append(f"Display restore failed: {err}")
        if self.tv_touched:
            self.ui.set_phase("Restoring TV")
            try:
                async with asyncio.timeout(TV_PROFILE_TIMEOUT):
                    # A fresh connection: hours of playback can leave a dead socket.
                    await self.client.connect()
                    result = await self.tv.apply(self.config.desktop_profile())
                failures += result.errors + result.warnings
                if self.display_touched and self.baseline is not None:
                    await self.confirm_display(desktop_state(self.baseline, hdr=self.config.desktop.hdr))
            except Exception as err:
                failures.append(f"TV restore failed: {err or type(err).__name__}")
        self.ui.set_phase("Disconnecting")
        await self.client.close()
        if self.display_touched and not failures:
            clear_baseline()
        for failure in failures:
            log(failure)
        return failures


# --- Entry points ---------------------------------------------------------

def _checkpoint(stop: asyncio.Event) -> None:
    if stop.is_set():
        raise Interrupted


async def play_movie(movie: Path, config: Config, ui: PlaybackUI, stop: asyncio.Event,
                     mpv_args: list[str]) -> int:
    with session_lock():
        path = await asyncio.to_thread(resolve_movie, movie)
        ui.movie = path
        # Reject unreadable media before touching (or pairing with) anything.
        media = await asyncio.to_thread(probe, path)
        ui.media = media
        station = Workstation(config, ui)
        result = 0
        try:
            await station.connect()
            _checkpoint(stop)
            await station.prepare_display(hdr=media.hdr, fps=media.fps)
            _checkpoint(stop)
            await station.prepare_tv(hdr=media.hdr)
            _checkpoint(stop)
            ui.set_phase("Playback")
            profile = config.movie_profile(hdr=media.hdr)
            targets = Targets(profile.picture_mode, profile.tru_motion)
            output = station.output.name if station.output is not None else None

            async def watch(pause: Pause) -> None:
                jobs = [PlaybackGuard(station.tv, targets, pause).run()]
                if media.hdr and output is not None:
                    jobs.append(hdrmeta.observe(output, path))
                await asyncio.gather(*jobs)

            status = await player.play(path, [*config.mpv.args, *mpv_args], ui, stop, guard=watch)
            if stop.is_set() or status == player.QUIT_BY_USER:
                result = 130
            elif status:
                log(f"mpv exited with status {status}.")
                result = status
        except Interrupted:
            result = 130
        except Exception as err:
            log(f"Playback failed: {err}")
            result = 1
        finally:
            failures = await station.restore()
        return 1 if failures and result == 0 else result


async def restore_desktop(config: Config, ui: PlaybackUI) -> int:
    """Return to the desktop profile, using a crashed session's saved display baseline if any."""
    with session_lock():
        station = Workstation(config, ui)
        try:
            await station.connect()
        except Exception as err:
            log(str(err))
            await station.client.close()
            return 1
        station.display_touched = station.tv_touched = True
        return 1 if await station.restore() else 0
