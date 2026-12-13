"""One TV remote action plus a fresh screenshot, for agent-driven menu work.

    python -m lg_tv_automation.remote observe
    python -m lg_tv_automation.remote button DOWN [--settle 0.35]
    python -m lg_tv_automation.remote launch com.webos.app.gameoptimizer
    python -m lg_tv_automation.remote done

Each call connects, performs at most one action, saves a screenshot and prints
one JSON object. It makes no decisions about menus, focus or toggle state:
whoever calls it reads the screenshot and chooses the next step. ``done``
returns to the HDMI input if another app is in front (close settings overlays
with BACK first: they sit on top of the HDMI app). HOME and EXIT are refused
because on a bare HDMI screen they open the TV's home menu.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
from pathlib import Path

from .config import client_key_path, load_config, state_dir
from .session import session_lock
from .tv import TvController
from .webos import IMAGE_TYPES, WebOSClient

BUTTONS = ("UP", "DOWN", "LEFT", "RIGHT", "ENTER", "BACK", "MENU", "QMENU", "ADVANCE_SETTING")
APPS = ("com.webos.app.gameoptimizer", *(f"com.webos.app.hdmi{i}" for i in range(1, 5)))


KEEP_SCREENSHOTS = 20


def save_image(data: bytes, destination: Path) -> Path:
    """Save a screenshot privately, keeping only the newest KEEP_SCREENSHOTS in its directory."""
    suffix = next(ext for magic, ext in IMAGE_TYPES.items() if data.startswith(magic))
    path = destination.with_suffix(suffix)
    path.write_bytes(data)
    path.chmod(0o600)
    shots = sorted((p for p in path.parent.iterdir() if p.suffix in (".jpg", ".png")), key=lambda p: p.name)
    for old in shots[:-KEEP_SCREENSHOTS]:
        old.unlink(missing_ok=True)
    return path


async def act(args: argparse.Namespace) -> dict:
    config = load_config()
    client = WebOSClient(config.tv.host, client_key_path(), port=config.tv.port, tls=config.tv.tls)
    tv = TvController(client, config.tv.input)
    result: dict = {"ok": True, "action_applied": False}
    with session_lock():
        try:
            await client.connect()
            # A failed round trip does not prove the TV ignored the action.
            if args.action in ("button", "launch", "done"):
                result["action_applied"] = "unknown"
                if args.action == "button":
                    await client.button(args.target)
                elif args.action == "launch":
                    await client.launch(args.target)
                else:
                    await tv.ensure_input()
                result["action_applied"] = True
            await asyncio.sleep(args.settle)
            data = await client.screenshot()
            directory = state_dir() / "screenshots"
            directory.mkdir(exist_ok=True, mode=0o700)
            name = time.strftime("%Y%m%d-%H%M%S") + f"-{time.monotonic_ns() % 1000:03d}"
            path = save_image(data, directory / name)
            result.update(screenshot=str(path), current_app=await client.current_app())
        except Exception as err:
            result.update(ok=False, error=str(err) or type(err).__name__)
        finally:
            await client.close()
    return result


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m lg_tv_automation.remote", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("observe", "button", "launch", "done"))
    parser.add_argument("target", nargs="?", help="key for button, app id for launch")
    parser.add_argument("--settle", type=float, help="seconds to wait before the screenshot (0–3)")
    args = parser.parse_args(argv)
    allowed = {"button": BUTTONS, "launch": APPS}.get(args.action)
    if (allowed is None) != (args.target is None):
        parser.error(f"{args.action} takes {'no target' if allowed is None else 'one target'}")
    if allowed is not None and args.target not in allowed:
        parser.error(f"{args.action} target must be one of: {', '.join(allowed)}")
    if args.settle is None:
        # Measured on the C4: overlays take ~2.5 s to draw, submenus ~1 s, focus moves ~0.5 s.
        key_settle = {"QMENU": 2.5, "ADVANCE_SETTING": 2.5, "MENU": 2.5, "ENTER": 1.2, "BACK": 1.0}
        args.settle = key_settle.get(args.target, .6) if args.action == "button" else \
            {"launch": 2.0, "done": .8}.get(args.action, 0)
    if not math.isfinite(args.settle) or not 0 <= args.settle <= 3:
        parser.error("--settle must be between 0 and 3 seconds")
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse(argv)
    try:
        result = asyncio.run(act(args))
    except RuntimeError as err:  # Config or lock problems.
        result = {"ok": False, "action_applied": False, "error": str(err)}
    print(json.dumps(result))
    raise SystemExit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
