"""Apply a TvProfile to the TV and verify what the API can verify.

The sequence below was established on the real TV (OLED, webOS 2024 firmware)
and each step exists for an observed reason:

* Input classification (label/icon) is functional, not cosmetic: a generic
  HDMI/PC classification kept Low Latency on for movies.
* Game Optimizer/ALLM/VRR/4:4:4 flags are hidden settings, written via Luna in
  a fixed order. Their visible state cannot be read back, so they are re-sent
  after any picture write (which can reset them).
* Picture mode writes can be ignored by one API and honoured by another, so
  three paths are tried, each verified by reading the mode back.
* The final picture mode was seen to drift after the HDMI writes, so it is
  checked once more and repaired at most once.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import TvProfile
from .log import log
from .webos import WebOSClient

VERIFY_TIMEOUT = 8.0
RETRY_BACKOFF = (.75, 1.5)  # Between picture-mode write paths.
SIGNAL_TIMEOUT = 6.0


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

    # --- Reads ------------------------------------------------------------

    async def input_info(self) -> dict[str, Any]:
        status = await self.client.request("com.webos.service.eim/getAllInputStatus")
        for device in status.get("devices", []):
            if device.get("id") == self.input_id:
                return device
        raise RuntimeError(f"TV does not report input {self.input_id}.")

    async def picture(self, key: str) -> Any:
        params: dict[str, Any] = {"category": "picture", "keys": [key]}
        if key != "pictureMode":
            params["current_app"] = True  # Motion settings belong to the active input's mode.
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

    async def ensure_signal(self) -> None:
        """KScreen can report a healthy output while the TV shows No Signal."""
        info = await self.input_info()
        if info.get("hdmiSignalExist", True):
            return
        await self.wait_for(self.input_info, lambda i: bool(i.get("hdmiSignalExist")),
                            f"{self.input_id} signal", timeout=SIGNAL_TIMEOUT, interval=.5)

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
        await asyncio.sleep(self.settle)

    # --- Picture ----------------------------------------------------------

    async def set_picture_mode(self, mode: str) -> bool:
        """Apply ``mode`` if needed, trying each write path until a read-back verifies. Returns whether it wrote."""
        if await self.picture("pictureMode") == mode:
            return False
        hdmi = self.input_id.lower().replace("_", "")
        dynamic_range = "dolbyHdr" if mode.lower().startswith("dolby") else "hdr" if mode.lower().startswith("hdr") else "sdr"
        writers = [
            ("current-app", lambda: self.client.luna("com.webos.settingsservice/setSystemSettings",
                                                     {"category": "picture", "settings": {"pictureMode": mode},
                                                      "current_app": True})),
            ("system", lambda: self.client.request("settings/setSystemSettings",
                                                   {"category": "picture", "settings": {"pictureMode": mode}})),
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
                await asyncio.sleep(RETRY_BACKOFF[index])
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

    # --- Whole profile ----------------------------------------------------

    async def apply(self, profile: TvProfile) -> ProfileResult:
        result = ProfileResult()

        async def step(description: str, operation: Callable[[], Awaitable[Any]], *, critical: bool) -> Any:
            try:
                return await operation()
            except Exception as err:
                result.note(f"{description} failed: {err}", critical=critical)
                return None

        await self.ensure_input()
        await step("Input classification", lambda: self.classify_input(profile), critical=True)
        errors_before = len(result.errors)
        await step("HDMI feature flags", lambda: self.set_game_features(profile.game_features), critical=True)
        hidden_ok = len(result.errors) == errors_before

        wrote = await step("Picture mode", lambda: self.set_picture_mode(profile.picture_mode), critical=False)
        wrote = wrote is not False  # Unknown (failed) writes count as writes.
        if profile.tru_motion is not None:
            motion = await step("TruMotion", lambda: self.set_tru_motion(profile.tru_motion, profile.picture_mode),
                                critical=False)
            wrote = wrote or motion is not False
        if hidden_ok and wrote:
            await step("HDMI feature flags (after picture changes)",
                       lambda: self.set_game_features(profile.game_features), critical=True)

        async def final_check() -> None:
            if not await self.set_picture_mode(profile.picture_mode):
                return  # Still correct: one read, no writes.
            if profile.tru_motion is not None:
                await self.set_tru_motion(profile.tru_motion, profile.picture_mode)
            if hidden_ok:
                await self.set_game_features(profile.game_features)
            await self.wait_for(lambda: self.picture("pictureMode"), lambda m: m == profile.picture_mode,
                                "Final picture mode", timeout=VERIFY_TIMEOUT)
            if profile.tru_motion is not None:
                await self.wait_for(lambda: self.picture("truMotionMode"), lambda v: v == profile.tru_motion,
                                    "Final TruMotion", timeout=3)

        await step("Final picture verification", final_check, critical=True)

        async def signal() -> None:
            await self.ensure_input()
            await self.ensure_signal()

        await step("HDMI signal check", signal, critical=True)
        return result
