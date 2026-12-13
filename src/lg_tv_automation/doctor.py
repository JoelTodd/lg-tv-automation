"""``lg-tv-play --doctor``: a fast, read-only health check of the whole setup.

Nothing here writes to the TV, the display or any file; it is safe to run at
any time and is the first thing to run after a system update.
"""

from __future__ import annotations

import asyncio
import fcntl
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import hdrmeta
from .config import Config, client_key_path, config_path, load_config, runtime_dir
from .display import Output, list_outputs, resolve_output_name
from .session import state_path
from .tv import TvController
from .webos import WebOSClient

SYMBOLS = {"ok": "✓", "warn": "!", "fail": "✗"}
COLOURS = {"ok": "32", "warn": "33", "fail": "31"}


@dataclass
class Check:
    status: str  # ok | warn | fail
    name: str
    detail: str
    fix: str = ""


def _version(*command: str) -> str | None:
    try:
        out = subprocess.run(command, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.split("\n", 1)[0].split(" Copyright")[0].strip() or None


def check_tools() -> Check:
    missing = [tool for tool in ("mpv", "ffprobe", "kscreen-doctor") if not shutil.which(tool)]
    if missing:
        return Check("fail", "Tools", f"missing: {', '.join(missing)}",
                     "sudo dnf install mpv ffmpeg-free kscreen")
    found = [_version("mpv", "--version") or "mpv", _version("ffprobe", "-version") or "ffprobe"]
    if not (shutil.which("pactl") and shutil.which("parec")):
        return Check("warn", "Tools", ", ".join(found) + "; no pactl/parec, so no audio spectrum",
                     "sudo dnf install pulseaudio-utils")
    return Check("ok", "Tools", ", ".join(found))


def check_display(config: Config) -> tuple[Check, Output | None]:
    try:
        outputs = list_outputs()
        name = resolve_output_name(config.display.output, outputs)
    except Exception as err:
        return Check("fail", "Display", str(err)), None
    output = next((o for o in outputs if o.name == name), None)
    how = "configured" if config.display.output != "auto" else "found by LG EDID"
    if output is None or not (output.connected and output.enabled) or output.mode is None:
        return Check("fail", "Display", f"{name} ({how}) is missing, disconnected or disabled"), output
    mode, state = output.mode, output.state
    vrr = {None: "no VRR", 0: "VRR never", 1: "VRR always", 2: "VRR automatic"}[state.vrr_policy]
    detail = (f"{name} ({how}): {mode.width}×{mode.height} @ {mode.refresh:.2f} Hz, "
              f"{'HDR' if state.hdr else 'SDR'}{'+WCG' if state.wcg else ''}, {vrr}")
    if state.hdr != config.desktop.hdr:
        return Check("warn", "Display", detail + " (not the desktop HDR setting)", "lg-tv-play --restore"), output
    return Check("ok", "Display", detail), output


FIX_EDID = "sudo bash scripts/edid-override.sh (in the lg-tv-automation repo), then reboot"


def check_edid_override(output: Output | None, cmdline: str | None = None,
                        drm: Path = Path("/sys/class/drm"), firmware: Path = Path("/usr/lib/firmware")) -> Check | None:
    """If the kernel has an EDID override, confirm it applies to the TV's connector."""
    if cmdline is None:
        cmdline = Path("/proc/cmdline").read_text()
    args = [arg.split("=", 1)[1] for arg in cmdline.split() if arg.startswith("drm.edid_firmware=")]
    if not args or output is None:
        return None
    entries = dict((item.split(":", 1) if ":" in item else ("*", item)) for item in args[-1].split(","))
    blob = entries.get(output.name) or entries.get("*")
    if blob is None:
        return Check("fail", "EDID override",
                     f"drm.edid_firmware targets {', '.join(sorted(entries))}, but the TV is {output.name} "
                     "this boot: the override is not applied", FIX_EDID)
    live = next(drm.glob(f"card*-{output.name}/edid"), None)
    try:
        applied = live is not None and live.read_bytes() == (firmware / blob).read_bytes()
    except OSError as err:
        return Check("fail", "EDID override", f"cannot compare {blob} with the live EDID: {err}")
    if not applied:
        return Check("fail", "EDID override", f"{blob} is configured for {output.name} but the live EDID differs",
                     FIX_EDID)
    gpus = len({path.name.split("-")[0] for path in drm.glob("card*-*")})
    if gpus > 1 and "*" not in entries and len(entries) == 1:
        return Check("warn", "EDID override",
                     f"{blob} active on {output.name}, but with {gpus} GPUs the connector name can change "
                     "between boots", FIX_EDID)
    return Check("ok", "EDID override", f"{blob} active on {output.name}")


async def check_tv(config: Config) -> Check:
    client = WebOSClient(config.tv.host, client_key_path(), port=config.tv.port, tls=config.tv.tls)
    tv = TvController(client, config.tv.input)
    started = time.monotonic()
    try:
        async with asyncio.timeout(10):
            await client.connect()
            elapsed = time.monotonic() - started
            app = await client.current_app()
            info = await tv.input_info()
            mode = await tv.picture("pictureMode")
            visible = await tv.picture_visible() if app == config.input_app else None
            try:
                sw = await client.request("com.webos.service.update/getCurrentSWInformation")
                firmware = f"{sw.get('product_name', 'webOS')} {sw.get('minor_ver', '?')}"
            except Exception:
                firmware = "firmware unknown"
    except Exception as err:
        return Check("fail", "TV", f"{config.tv.host}: {err or type(err).__name__}",
                     "Is the TV on and on the network? First connection needs the pairing prompt accepted.")
    finally:
        await client.close()
    desktop = config.desktop_profile()
    problems = []
    if app != config.input_app:
        problems.append(f"showing {app}, not {config.input_app}")
    if not info.get("hdmiSignalExist", True):
        problems.append("no HDMI signal")
    elif visible is False:
        return Check("fail", "TV", f"{config.tv.host}: reports an HDMI signal but its screenshot shows no picture",
                     "Unplug and replug the HDMI cable at the TV, or turn the TV off and on")
    label = f"{info.get('label')}/{Path(str(info.get('icon'))).stem}"
    if label != f"{desktop.label}/{desktop.icon}":
        problems.append(f"input classified as {label}")
    if mode != desktop.picture_mode:
        problems.append(f"picture mode {mode}")
    shown = {True: "picture on screen", False: "no picture", None: "picture not measured"}[visible]
    detail = (f"{config.tv.host} ({firmware}), {config.tv.input} '{info.get('label')}', {mode}, {shown}, "
              f"connected in {elapsed:.2f}s")
    if problems:
        return Check("warn", "TV", detail + " — " + "; ".join(problems) + " (not the desktop profile)",
                     "lg-tv-play --restore")
    return Check("ok", "TV", detail)


def check_hdr_metadata() -> Check:
    """What KWin sent the TV during the last HDR film (recorded by the session; nothing is read live)."""
    seen = hdrmeta.last()
    if seen is None:
        return Check("ok", "HDR metadata", "not seen yet: recorded during the next HDR film")
    info, when = seen
    if info.has_metadata:
        return Check("warn", "HDR metadata", f"KWin now passes it on ({info.describe()}; {when})",
                     "the TV could tone-map per film: see docs/workstation.md, HDR tone mapping")
    return Check("ok", "HDR metadata", f"KWin sends none ({when}): mpv tone-maps, the TV runs HGIG")


def check_session() -> Check:
    with (runtime_dir() / "lg-tv-play.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return Check("warn", "Session", "a playback or maintenance session is running")
        fcntl.flock(handle, fcntl.LOCK_UN)
    if state_path().exists():
        return Check("warn", "Session", "an earlier session ended without restoring the desktop",
                     "lg-tv-play --restore")
    return Check("ok", "Session", "idle")


def report(check: Check, *, colour: bool) -> None:
    symbol = SYMBOLS[check.status]
    if colour:
        symbol = f"\x1b[{COLOURS[check.status]}m{symbol}\x1b[0m"
    print(f"{symbol} {check.name:<14} {check.detail}")
    if check.fix:
        print(f"  {'':<14} fix: {check.fix}")


async def run_doctor() -> int:
    colour = sys.stdout.isatty()
    checks = [check_tools()]
    report(checks[-1], colour=colour)
    try:
        config = load_config()
        checks.append(Check("ok", "Config", f"{config_path()}"))
    except RuntimeError as err:
        checks.append(Check("fail", "Config", str(err).split("\n")[0]))
        config = None
    report(checks[-1], colour=colour)
    if config is not None:
        tv = asyncio.create_task(check_tv(config))  # Overlap the network round trips.
        display, output = await asyncio.to_thread(check_display, config)
        checks.append(display)
        report(display, colour=colour)
        if (edid := check_edid_override(output)) is not None:
            checks.append(edid)
            report(edid, colour=colour)
        checks.append(await tv)
        report(checks[-1], colour=colour)
        checks.append(check_hdr_metadata())
        report(checks[-1], colour=colour)
    checks.append(check_session())
    report(checks[-1], colour=colour)
    return 1 if any(c.status == "fail" for c in checks) else 0

