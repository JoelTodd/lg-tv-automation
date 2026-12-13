"""KScreen output state: find the TV's output, plan movie/desktop states, apply them.

Every change for one transition (mode, VRR policy, HDR, WCG) is sent in a
single atomic ``kscreen-doctor`` call, so the HDMI link retrains at most once.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

VRR_POLICIES = {0: "never", 1: "always", 2: "automatic"}
LG_EDID_VENDOR = "GSM"  # LG Electronics' PNP id ("GoldStar").
MAX_SPEED_CHANGE = 0.01  # mpv's default --video-sync-max-video-change (1%).


@dataclass(frozen=True)
class Mode:
    id: str
    width: int
    height: int
    refresh: float


@dataclass(frozen=True)
class DisplayState:
    """What playback changes and restoration puts back."""

    mode_id: str
    hdr: bool
    wcg: bool
    vrr_policy: int | None  # None when the output has no VRR capability.

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict) -> DisplayState:
        return cls(str(data["mode_id"]), bool(data["hdr"]), bool(data["wcg"]), data.get("vrr_policy"))


@dataclass(frozen=True)
class Output:
    name: str
    connected: bool
    enabled: bool
    state: DisplayState
    modes: tuple[Mode, ...]

    @property
    def mode(self) -> Mode | None:
        return next((m for m in self.modes if m.id == self.state.mode_id), None)

    @classmethod
    def from_kscreen(cls, data: dict[str, Any]) -> Output:
        modes = tuple(
            Mode(str(m["id"]), int(m["size"]["width"]), int(m["size"]["height"]), float(m["refreshRate"]))
            for m in data.get("modes", [])
        )
        vrr = data.get("vrrPolicy")
        return cls(
            name=str(data["name"]), connected=bool(data.get("connected", True)),
            enabled=bool(data.get("enabled", True)), modes=modes,
            state=DisplayState(str(data.get("currentModeId")), bool(data.get("hdr")),
                               bool(data.get("wcg")), vrr if vrr in VRR_POLICIES else None),
        )


# --- Output discovery -------------------------------------------------------

def edid_vendor(edid: bytes) -> str | None:
    """Decode the three-letter PNP manufacturer id from EDID bytes 8-9."""
    if len(edid) < 10 or edid[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        return None
    value = int.from_bytes(edid[8:10], "big")
    return "".join(chr(((value >> shift) & 0x1F) + 64) for shift in (10, 5, 0))


def find_tv_connector(drm: Path = Path("/sys/class/drm")) -> str | None:
    """Name of the connected DRM connector showing an LG EDID, e.g. ``HDMI-A-3``.

    DRM numbering depends on which GPUs are enabled and probe order (enabling
    an iGPU renamed HDMI-A-1 to HDMI-A-3), so the output is found by EDID.
    """
    for connector in sorted(drm.glob("card*-*")):
        try:
            if (connector / "status").read_text().strip() != "connected":
                continue
            if edid_vendor((connector / "edid").read_bytes()) == LG_EDID_VENDOR:
                return connector.name.split("-", 1)[1]
        except OSError:
            continue
    return None


def resolve_output_name(configured: str, outputs: list[Output]) -> str:
    if configured != "auto":
        return configured
    name = find_tv_connector()
    if name is not None:
        return name
    connected = [o.name for o in outputs if o.connected and o.enabled]
    if len(connected) == 1:
        return connected[0]
    raise RuntimeError(f"Cannot tell which output is the TV (connected: {', '.join(connected) or 'none'}). "
                       "Set [display] output in config.toml.")


# --- Planning ---------------------------------------------------------------

def cadence_fits(refresh: float, fps: float) -> bool:
    """Whether every frame can be shown for a whole number of refreshes.

    mpv's display-resample covers up to a 1% speed change, so 24.000 fps at
    119.88 Hz fits while 25 fps (4.795 refreshes per frame) judders.
    """
    repeats = round(refresh / fps)
    return repeats >= 1 and abs(refresh / (fps * repeats) - 1) <= MAX_SPEED_CHANGE


def choose_mode(output: Output, fps: float | None) -> Mode | None:
    """Keep the current mode unless another at the same resolution suits ``fps``."""
    current = output.mode
    if current is None or fps is None or cadence_fits(current.refresh, fps):
        return current
    candidates = [m for m in output.modes
                  if (m.width, m.height) == (current.width, current.height) and cadence_fits(m.refresh, fps)]
    # Prefer the highest refresh: least latency for the mpv OSD and cursor.
    return max(candidates, key=lambda m: m.refresh, default=current)


def movie_state(output: Output, *, hdr: bool, fps: float | None, match_refresh: bool) -> DisplayState:
    mode = choose_mode(output, fps) if match_refresh else output.mode
    return DisplayState(
        mode_id=mode.id if mode else output.state.mode_id, hdr=hdr, wcg=hdr,
        vrr_policy=0 if output.state.vrr_policy is not None else None,
    )


def desktop_state(baseline: DisplayState, *, hdr: bool) -> DisplayState:
    return DisplayState(baseline.mode_id, hdr=hdr, wcg=hdr, vrr_policy=baseline.vrr_policy)


def actions(output: Output, target: DisplayState) -> list[str]:
    """kscreen-doctor arguments that move ``output`` to ``target``."""
    prefix, now, result = f"output.{output.name}", output.state, []
    if target.mode_id != now.mode_id:
        result.append(f"{prefix}.mode.{target.mode_id}")
    # Only touch VRR on outputs that expose a policy (the patched EDID removes it).
    if now.vrr_policy is not None and target.vrr_policy in VRR_POLICIES and target.vrr_policy != now.vrr_policy:
        result.append(f"{prefix}.vrrpolicy.{VRR_POLICIES[target.vrr_policy]}")
    if target.hdr != now.hdr:
        result.append(f"{prefix}.hdr.{'enable' if target.hdr else 'disable'}")
    if target.wcg != now.wcg:
        result.append(f"{prefix}.wcg.{'enable' if target.wcg else 'disable'}")
    return result


def matches(output: Output, target: DisplayState) -> bool:
    return not actions(output, target)


# --- KScreen I/O ------------------------------------------------------------

def _kscreen(*args: str, timeout: float) -> str:
    try:
        return subprocess.run(["kscreen-doctor", *args], capture_output=True, text=True,
                              timeout=timeout, check=True).stdout
    except FileNotFoundError:
        raise RuntimeError("kscreen-doctor is not installed.") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"kscreen-doctor timed out after {timeout:g}s.") from None
    except subprocess.CalledProcessError as err:
        raise RuntimeError(f"kscreen-doctor failed: {(err.stderr or err.stdout).strip()}") from None


def list_outputs(*, timeout: float = 6.0) -> list[Output]:
    return [Output.from_kscreen(o) for o in json.loads(_kscreen("-j", timeout=timeout))["outputs"]]


class Display:
    def __init__(self, configured_output: str):
        self.configured = configured_output
        self.name: str | None = None

    def read(self, *, timeout: float = 6.0) -> Output:
        """Current state, retrying while KScreen briefly loses the output during link retraining."""
        deadline = time.monotonic() + timeout
        error: Exception | None = None
        while True:
            try:
                outputs = list_outputs(timeout=max(.5, deadline - time.monotonic()))
                self.name = self.name or resolve_output_name(self.configured, outputs)
                output = next((o for o in outputs if o.name == self.name), None)
                if output is not None:
                    return output
                error = RuntimeError(f"output {self.name} is missing")
            except (RuntimeError, ValueError, KeyError, TypeError) as err:
                error = err
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Display output unavailable: {error}")
            time.sleep(.25)

    def capture(self) -> Output:
        output = self.read()
        if not (output.connected and output.enabled) or output.mode is None:
            raise RuntimeError(f"Output {output.name} is disconnected, disabled or has no active mode.")
        return output

    def apply(self, target: DisplayState, *, timeout: float = 8.0) -> bool:
        """Move to ``target`` and wait until KScreen reports it. Returns whether anything changed."""
        output = self.read()
        changes = actions(output, target)
        if not changes:
            return False
        _kscreen(*changes, timeout=timeout)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if matches(self.read(timeout=max(.5, deadline - time.monotonic())), target):
                    return True
            except RuntimeError:
                pass
            time.sleep(.2)
        raise RuntimeError(f"{output.name} did not reach {target} within {timeout:g}s.")
