"""Apply a TvProfile to the TV and verify what the API can verify.

Behaviour of the real TV (LG C4, webOS 24, firmware 23.30, measured Dec 2026)
that shapes the sequence:

* Input classification (label/icon) is functional, not cosmetic: a generic
  HDMI/PC classification kept Low Latency on for movies.
* Game Optimizer/ALLM/VRR/4:4:4 are hidden settings, written via Luna in a
  fixed order and not readable.
* Changing the Game Optimizer master switch makes the TV renegotiate HDMI:
  the signal drops ~0.75 s after the write and returns ~2.4 s later. KWin
  loses the output (and the HDMI audio sink) for part of that time, so mpv
  must not start until the signal is back.
* The TV keeps a picture mode per 4:4:4 Pass Through state and loads it when
  that flag changes, overriding an earlier picture write. A picture write
  made while the signal is down is also undone when it returns. So: flags
  first, wait out the renegotiation, then picture mode and TruMotion.
* Picture writes never reset the flags (re-sending them changes nothing), so
  they are written once.
* Of the three picture-mode write paths only the SSAP system one verifies
  reliably (~0.1 s); the others are fallbacks.
"""

from __future__ import annotations

import asyncio
import functools
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from .config import TvProfile
from .log import log
from .webos import WebOSClient

PICTURE_FRESH = 3.0  # Seconds a screenshot-confirmed picture counts as current.
BLACK_MEAN, BLACK_SPREAD = 2.0, 6.0  # 0-255 grey. Measured: no picture 0.1/3.1, desktop 24/25.
VERIFY_TIMEOUT = 3.0   # Per picture-mode write path; the system path verifies in ~0.1 s.
SIGNAL_TIMEOUT = 6.0   # For the HDMI signal to come back.


@functools.lru_cache(maxsize=4)
def image_stats(data: bytes) -> tuple[float, float]:
    """Mean and standard deviation of a JPEG/PNG's grey levels (decoded small by ffmpeg)."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-vf", "scale=96:54", "-f", "rawvideo",
                          "-pix_fmt", "gray", "-"], input=data, capture_output=True, timeout=5, check=True).stdout
    if not raw:
        raise ValueError("empty image")
    pixels = np.frombuffer(raw, np.uint8).astype(np.float32)
    return float(pixels.mean()), float(pixels.std())


def is_picture(mean: float, spread: float) -> bool:
    return mean >= BLACK_MEAN or spread >= BLACK_SPREAD


@dataclass
class ProfileResult:
    warnings: list[str] = field(default_factory=list)  # Degraded but watchable.
    errors: list[str] = field(default_factory=list)    # Wrong input, no signal or wrong final mode.

    def note(self, problem: str, *, critical: bool) -> None:
        (self.errors if critical else self.warnings).append(problem)
        log(problem)


class TvController:
    def __init__(self, client: WebOSClient, input_id: str, *, settle: float = 1.0):
        self.client = client
        self.input_id = input_id
        self.input_app = f"com.webos.app.{input_id.lower().replace('_', '')}"
        self.settle = settle
        self._screenshot_failed = False
        self._picture_seen = float("-inf")

    # --- Reads ------------------------------------------------------------

    async def input_info(self) -> dict[str, Any]:
        status = await self.client.request("com.webos.service.eim/getAllInputStatus")
        for device in status.get("devices", []):
            if device.get("id") == self.input_id:
                return device
        raise RuntimeError(f"TV does not report input {self.input_id}.")

    async def picture(self, key: str) -> Any:
        params: dict[str, Any] = {"category": "picture", "keys": [key]}
        if key == "truMotionMode":
            # Motion settings are read from the active input's mode. hdrDynamicToneMapping is the other way
            # round: with current_app the C4 answers "no matched result from DB".
            params["current_app"] = True
        return (await self.client.request("settings/getSystemSettings", params))["settings"][key]

    async def wait_for(self, fetch: Callable[[], Awaitable[Any]], wanted: Callable[[Any], bool],
                       what: str, *, timeout: float = 4.0, interval: float = .25) -> Any:
        deadline, value = time.monotonic() + timeout, None
        interval = min(interval, timeout / 4)
        while True:
            value = await fetch()
            if wanted(value):
                return value
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{what} did not verify (last value {value!r}).")
            await asyncio.sleep(interval)

    # --- Input ------------------------------------------------------------

    async def ensure_input(self) -> None:
        """Return to the workstation's HDMI input if anything else is in front."""
        if await self.client.current_app() != self.input_app:
            await self.client.launch(self.input_app)
            await self.wait_for(self.client.current_app, lambda app: app == self.input_app,
                                "Active HDMI input", interval=.1)

    async def signal(self) -> bool:
        return bool((await self.input_info()).get("hdmiSignalExist", True))

    async def picture_visible(self) -> bool | None:
        """Whether the TV is showing a picture, measured from its own screenshot; None if unmeasurable.

        ``hdmiSignalExist`` lags: the screen goes black ~0.1 s after a Game
        Optimizer write but the flag stays true for ~0.8 s, and once (Oct
        2026) the TV showed No Signal while everything reported connected.
        """
        try:
            stats = await asyncio.to_thread(image_stats, await self.client.screenshot())
        except Exception as err:
            if not self._screenshot_failed:
                log(f"Cannot measure the TV picture ({err}); relying on its signal flag.")
                self._screenshot_failed = True
            return None
        return is_picture(*stats)

    async def showing(self) -> bool:
        """Signal flag and picture both say the PC's picture is on screen."""
        return await self.signal() and await self.picture_visible() is not False

    async def ensure_picture(self, what: str = "HDMI signal") -> None:
        """Wait (up to SIGNAL_TIMEOUT) until the TV has a signal and shows a picture.

        The signal flag is polled (~10 ms a read) and the picture confirmed
        with one screenshot (~0.45 s with a picture) once the flag is up. A
        confirmation from the last PICTURE_FRESH seconds is reused.
        """
        deadline = time.monotonic() + SIGNAL_TIMEOUT
        while True:
            signal = await self.signal()
            if signal and time.monotonic() - self._picture_seen < PICTURE_FRESH:
                return
            visible = await self.picture_visible() if signal else False
            if signal and visible is not False:
                self._picture_seen = time.monotonic()
                return
            if time.monotonic() >= deadline:
                if signal:
                    raise RuntimeError(f"The TV reports an {self.input_id} signal but shows no picture "
                                       f"(waited {SIGNAL_TIMEOUT:g}s for the {what}).")
                raise RuntimeError(f"No {self.input_id} signal (waited {SIGNAL_TIMEOUT:g}s for the {what}).")
            await asyncio.sleep(.1)

    async def await_renegotiation(self) -> None:
        """Watch ``settle`` seconds for the blackout a Game Optimizer change causes; if it comes, wait it out.

        Screenshots go black ~0.1 s after the write, ~0.7 s before the signal
        flag drops, so they are what detects the start.
        """
        self._picture_seen = float("-inf")
        deadline = time.monotonic() + self.settle
        while time.monotonic() < deadline:
            signal = await self.signal()
            visible = await self.picture_visible() if signal else False
            if not signal or visible is False:
                await self.ensure_picture("HDMI renegotiation")
                return
            if visible:
                self._picture_seen = time.monotonic()

    async def classify_input(self, profile: TvProfile) -> None:
        def ok(info: dict) -> bool:
            return info.get("label") == profile.label and Path(str(info.get("icon"))).stem == profile.icon
        if ok(await self.input_info()):
            return
        await self.client.request("com.webos.service.eim/setDeviceInfo",
                                  {"id": self.input_id, "icon": f"{profile.icon}.png", "label": profile.label})
        await self.wait_for(self.input_info, ok, f"{self.input_id} label/icon")

    # --- Hidden HDMI features ---------------------------------------------

    async def _hidden(self, settings: dict[str, Any]) -> None:
        await self.client.luna("com.webos.settingsservice/setSystemSettings",
                               {"category": "other", "settings": settings})

    async def set_game_features(self, enabled: bool) -> None:
        """Game Optimizer master switch first when enabling, last when disabling; 4:4:4 always last."""
        port = self.input_id.rsplit("_", 1)[-1]
        value = "on" if enabled else "off"
        master = {"gameMode": {f"hdmi{port}": value}}
        if enabled:
            await self._hidden(master)
        await self._hidden({"gameOptimization": value, f"gameOptimizationHDMI{port}": value})
        await self._hidden({"enableALLM": value, "inputOptimization": value, "enableQuickGame": value})
        if not enabled:
            await self._hidden(master)
        await self._hidden({f"444BypassHDMI{port}": value})
        await self.await_renegotiation()

    # --- Picture ----------------------------------------------------------

    async def set_picture_mode(self, mode: str) -> bool:
        """Apply ``mode`` if needed, trying each write path until a read-back verifies. Returns whether it wrote."""
        if await self.picture("pictureMode") == mode:
            return False
        hdmi = self.input_id.lower().replace("_", "")
        dynamic_range = "dolbyHdr" if mode.lower().startswith("dolby") else "hdr" if mode.lower().startswith("hdr") else "sdr"
        writers = [
            ("system", lambda: self.client.request("settings/setSystemSettings",
                                                   {"category": "picture", "settings": {"pictureMode": mode}})),
            ("current-app", lambda: self.client.luna("com.webos.settingsservice/setSystemSettings",
                                                     {"category": "picture", "settings": {"pictureMode": mode},
                                                      "current_app": True})),
            ("per-input", lambda: self.client.luna("com.webos.settingsservice/setSystemSettings",
                                                   {"category": f"picture${hdmi}.x.2d.{dynamic_range}",
                                                    "settings": {"pictureMode": mode}})),
        ]
        for index, (name, write) in enumerate(writers):
            try:
                await self.ensure_input()
                await write()
                await self.wait_for(lambda: self.picture("pictureMode"), lambda m: m == mode,
                                    "Picture mode", timeout=VERIFY_TIMEOUT)
                return True
            except Exception as err:
                if index == len(writers) - 1:
                    raise
                log(f"{name} picture-mode write did not verify; trying the next path ({err}).")
        raise AssertionError("unreachable")

    async def set_tru_motion(self, value: str, mode: str) -> bool:
        """Set motion on the active mode, falling back to the per-mode setting. Returns whether it wrote."""
        if await self.picture("truMotionMode") == value:
            return False
        hdmi = self.input_id.lower().replace("_", "")
        writers = [
            lambda: self.client.luna("com.webos.settingsservice/setSystemSettings",
                                     {"category": "picture", "settings": {"truMotionMode": value}, "current_app": True}),
            lambda: self.client.luna("com.webos.settingsservice/setSystemSettings",
                                     {"category": f"picture${hdmi}.{mode}.2d.x",
                                      "settings": {"truMotionMode": value}, "current_app": True}),
        ]
        for index, write in enumerate(writers):
            try:
                await write()
                await self.wait_for(lambda: self.picture("truMotionMode"), lambda v: v == value,
                                    "TruMotion", timeout=3)
                return True
            except Exception:
                if index == len(writers) - 1:
                    raise
        raise AssertionError("unreachable")

    async def set_tone_mapping(self, value: str) -> bool:
        """HDR Dynamic Tone Mapping of the active picture mode (stored per mode). Returns whether it wrote."""
        if await self.picture("hdrDynamicToneMapping") == value:
            return False
        await self.client.request("settings/setSystemSettings",
                                  {"category": "picture", "settings": {"hdrDynamicToneMapping": value}})
        await self.wait_for(lambda: self.picture("hdrDynamicToneMapping"), lambda v: v == value,
                            "Tone mapping", timeout=VERIFY_TIMEOUT)
        return True

    # --- Whole profile ----------------------------------------------------

    async def apply(self, profile: TvProfile) -> ProfileResult:
        result = ProfileResult()

        async def step(description: str, operation: Callable[[], Awaitable[Any]], *, critical: bool) -> Any:
            try:
                return await operation()
            except Exception as err:
                result.note(f"{description} failed: {err}", critical=critical)
                return None

        async def picture() -> None:
            await step("Picture mode", lambda: self.set_picture_mode(profile.picture_mode), critical=False)
            if profile.tru_motion is not None:
                await step("TruMotion", lambda: self.set_tru_motion(profile.tru_motion, profile.picture_mode),
                           critical=False)
            if profile.tone_mapping is not None:
                await step("Tone mapping", lambda: self.set_tone_mapping(profile.tone_mapping), critical=False)

        async def final_check() -> None:
            await self.ensure_input()
            await self.ensure_picture()
            mode = await self.picture("pictureMode")
            motion = await self.picture("truMotionMode") if profile.tru_motion is not None else None
            tone = await self.picture("hdrDynamicToneMapping") if profile.tone_mapping is not None else None
            if mode != profile.picture_mode or motion != profile.tru_motion or tone != profile.tone_mapping:
                log(f"Picture settings changed to {mode}/{motion}/{tone} after being applied; repairing once.")
                await self.set_picture_mode(profile.picture_mode)
                if profile.tru_motion is not None:
                    await self.set_tru_motion(profile.tru_motion, profile.picture_mode)
                if profile.tone_mapping is not None:
                    await self.set_tone_mapping(profile.tone_mapping)

        await self.ensure_input()
        await step("Input classification", lambda: self.classify_input(profile), critical=True)
        await step("HDMI feature flags", lambda: self.set_game_features(profile.game_features), critical=True)
        await picture()
        await step("Final check", final_check, critical=True)
        return result
