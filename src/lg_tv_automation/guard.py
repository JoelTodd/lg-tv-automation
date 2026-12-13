"""Watch the TV during playback and undo what it changes on its own.

Measured on the C4 (firmware 23.30): its settings API reports a database,
not the screen, and during an HDMI renegotiation that database flips through
intermediate picture modes (e.g. the SDR mode while the HDR signal is
absent) before the TV reloads the one it remembers. It pushes picture-mode
and TruMotion changes over SSAP subscriptions, but never signal changes.

So the guard polls ``hdmiSignalExist`` (cheap) and treats pushes as a prompt
to look now, and judges only once the picture is back and the TV has been
quiet for QUIET seconds:

* Blackout (no signal): pause mpv unless the viewer already had, wait for the
  picture (screenshot-verified), let the TV settle, put back the picture
  mode/TruMotion it reloaded, resume.
* A picture change on a steady picture: the viewer used the remote, so it
  becomes the new target.

The guard is best effort: its own failures are logged and never stop
playback. If the connection drops, it reconnects every RECONNECT_DELAY s.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .log import log
from .tv import TvController

POLL_INTERVAL = 0.5    # Signal polling; the TV doesn't push signal changes.
QUIET = 1.5            # Seconds without pushes before the TV's state is judged.
SETTLE_LIMIT = 15.0    # Judge anyway after this long.
RECONNECT_DELAY = 10.0

# pause(True) pauses and returns whether it did (False if already paused); pause(False) resumes.
Pause = Callable[[bool], Awaitable[bool]]


@dataclass
class Targets:
    picture_mode: str
    tru_motion: str | None


class PlaybackGuard:
    def __init__(self, tv: TvController, targets: Targets, pause: Pause):
        self.tv, self.targets, self.pause = tv, targets, pause
        self.pushed = asyncio.Event()
        self.closed = asyncio.Event()
        self.repairs = 0

    async def run(self) -> None:
        while True:
            try:
                await self._watch()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                log(f"TV guard: {err}")
            await asyncio.sleep(RECONNECT_DELAY)
            try:
                await self.tv.client.connect()
            except Exception:
                continue

    async def _watch(self) -> None:
        self.closed.clear()
        keys = ["pictureMode"] + (["truMotionMode"] if self.targets.tru_motion is not None else [])
        pumps = [asyncio.create_task(self._pump(key)) for key in keys]
        try:
            while True:
                try:
                    await asyncio.wait_for(self.pushed.wait(), POLL_INTERVAL)
                except TimeoutError:
                    pass
                if self.closed.is_set():
                    raise RuntimeError("lost the TV connection; reconnecting")
                pushed = self.pushed.is_set()
                self.pushed.clear()
                if not await self.tv.signal():
                    await self._blackout()
                elif pushed:
                    await self._settle()
                    if not await self.tv.showing():
                        await self._blackout()
                    else:
                        await self._adopt()
        finally:
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)

    async def _pump(self, key: str) -> None:
        payload = {"category": "picture", "keys": [key]}
        if key != "pictureMode":
            payload["current_app"] = True
        first = True
        try:
            async for _ in self.tv.client.subscribe("settings/getSystemSettings", payload):
                if not first:
                    self.pushed.set()
                first = False
        finally:
            self.closed.set()
            self.pushed.set()

    async def _settle(self) -> None:
        """Return once no push has arrived for QUIET seconds (at most SETTLE_LIMIT)."""
        deadline = time.monotonic() + SETTLE_LIMIT
        while time.monotonic() < deadline:
            self.pushed.clear()
            try:
                await asyncio.wait_for(self.pushed.wait(), QUIET)
            except TimeoutError:
                return

    async def _blackout(self) -> None:
        paused = await self.pause(True)
        log("The TV lost the picture" + ("; paused playback." if paused else "."))
        while not await self.tv.showing():  # noqa: ASYNC110 (polling the TV, not a local flag)
            await asyncio.sleep(.25)
        await self._settle()
        await self._repair()
        if paused:
            await self.pause(False)
            log("The picture is back; resumed playback.")
        self.pushed.clear()

    async def _state(self) -> tuple[str, str | None]:
        mode = await self.tv.picture("pictureMode")
        motion = await self.tv.picture("truMotionMode") if self.targets.tru_motion is not None else None
        return mode, motion

    async def _adopt(self) -> None:
        mode, motion = await self._state()
        if (mode, motion) != (self.targets.picture_mode, self.targets.tru_motion):
            log(f"Picture changed to {mode}/{motion} during playback (remote control?); keeping it.")
            self.targets.picture_mode, self.targets.tru_motion = mode, motion

    async def _repair(self) -> None:
        mode, motion = await self._state()
        if (mode, motion) == (self.targets.picture_mode, self.targets.tru_motion):
            return
        self.repairs += 1
        log(f"The TV switched to {mode}/{motion} by itself; restoring "
            f"{self.targets.picture_mode}/{self.targets.tru_motion}.")
        try:
            await self.tv.set_picture_mode(self.targets.picture_mode)
            if self.targets.tru_motion is not None:
                await self.tv.set_tru_motion(self.targets.tru_motion, self.targets.picture_mode)
        except Exception as err:
            log(f"TV guard could not restore the picture settings: {err}")
