"""Run mpv, observe it over JSON IPC, and stop it on request.

mpv keeps the terminal's stdin, so its keyboard shortcuts work under the
dashboard. With the dashboard active, mpv's own output goes to a private PTY
and is shown as diagnostics instead of scribbling over the screen.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import pty
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, suppress
from importlib import resources
from pathlib import Path

from .dashboard import PROPERTIES, PlaybackUI
from .guard import Pause
from .spectrum import watch_spectrum

PROFILE = resources.files(__package__).joinpath("mpv.conf")
DASHBOARD_ARGS = ("--terminal=yes", "--msg-level=all=warn", "--msg-color=no", "--term-status-msg=")
QUIT_BY_USER = 4  # mpv's exit status for Ctrl+C / signals.
EXIT_GRACE = 5.0  # Seconds mpv gets to exit after playback ends before it is stopped.


def command(movie: Path, ipc: Path, *, dashboard: bool, extra: list[str]) -> list[str]:
    return ["mpv", f"--include={PROFILE}", f"--input-ipc-server={ipc}",
            *(DASHBOARD_ARGS if dashboard else ()), *extra, "--", str(movie)]


async def ipc(path: Path, *command: object, timeout: float = 3) -> object:
    """One mpv IPC command on a connection of its own; returns its ``data``."""
    async with asyncio.timeout(timeout):
        reader, writer = await asyncio.open_unix_connection(path)
        try:
            writer.write(json.dumps({"command": list(command), "request_id": 1}).encode() + b"\n")
            await writer.drain()
            while line := await reader.readline():
                reply = json.loads(line)
                if reply.get("request_id") == 1:
                    if reply.get("error") not in (None, "success"):
                        raise RuntimeError(f"mpv {command[0]} failed: {reply['error']}")
                    return reply.get("data")
            raise RuntimeError("mpv closed its IPC connection.")
        finally:
            writer.close()


def pauser(path: Path) -> Pause:
    async def pause(on: bool) -> bool:
        try:
            if on and await ipc(path, "get_property", "pause"):
                return False  # Already paused by the viewer: leave it to them.
            await ipc(path, "set_property", "pause", on)
            return True
        except (OSError, TimeoutError, RuntimeError, ValueError):
            return False
    return pause


class PtyOutput:
    """A PTY whose slave end is mpv's stdout/stderr and whose master we read."""

    async def __aenter__(self) -> PtyOutput:
        master, self.slave = pty.openpty()
        self._pipe = os.fdopen(master, "rb", buffering=0)
        self.reader = asyncio.StreamReader()
        self._transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(self.reader), self._pipe)
        return self

    def close_slave(self) -> None:
        if self.slave is not None:
            os.close(self.slave)
            self.slave = None

    async def __aexit__(self, *_exc) -> None:
        self.close_slave()
        self._transport.close()


async def observe(ipc: Path, ui: PlaybackUI, finished: asyncio.Event) -> None:
    """Feed IPC events to the UI. ``finished`` is set when a file ends or the IPC connection closes."""
    writer = None
    try:
        async with asyncio.timeout(5):
            while True:
                try:
                    reader, writer = await asyncio.open_unix_connection(ipc)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    await asyncio.sleep(.05)
            for index, name in enumerate(PROPERTIES):
                writer.write(json.dumps({"command": ["observe_property", index, name]}).encode() + b"\n")
            await writer.drain()
        ui.telemetry = "Live"
        while line := await reader.readline():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                ui.player_event(event)
                kind = event.get("event")
                if kind == "end-file":
                    finished.set()
                elif kind == "start-file":
                    finished.clear()  # Another playlist entry.
    except (OSError, TimeoutError) as err:
        ui.notice(f"Player telemetry unavailable: {err or type(err).__name__}")
    finally:
        ui.telemetry = "Unavailable"
        finished.set()
        if writer is not None:
            writer.close()


async def exit_overdue(proc: asyncio.subprocess.Process, finished: asyncio.Event) -> None:
    """Return once mpv has failed to exit EXIT_GRACE seconds after playback ended.

    Guards against shutdown deadlocks in the GPU driver (seen with Vulkan Video
    decoding), which would otherwise leave the TV in the movie profile forever.
    """
    while True:
        await finished.wait()
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), EXIT_GRACE)
        except TimeoutError:
            if finished.is_set():
                return
        else:
            await asyncio.Event().wait()  # Exited: never return.


async def relay_output(reader: asyncio.StreamReader, ui: PlaybackUI) -> None:
    """Turn mpv's terminal output into diagnostics, in bounded chunks."""
    pending = b""
    while True:
        try:
            chunk = await reader.read(4096)
        except OSError as err:
            if err.errno != errno.EIO:  # EIO is how Linux reports PTY EOF.
                ui.notice(f"Player output unavailable: {err}")
            break
        if not chunk:
            break
        *lines, pending = (pending + chunk).replace(b"\r", b"\n").split(b"\n")
        if len(pending) >= 4096:
            lines.append(pending)
            pending = b""
        for line in lines:
            ui.notice(line.decode(errors="replace"))
    if pending:
        ui.notice(pending.decode(errors="replace"))


async def stop_process(proc: asyncio.subprocess.Process, *, grace: float = 3.0) -> None:
    if proc.returncode is not None:
        return
    with suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), grace)
    except TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


async def play(movie: Path, extra: list[str], ui: PlaybackUI, stop: asyncio.Event,
               guard: Callable[[Pause], Awaitable[None]] | None = None) -> int:
    """Play until mpv exits or ``stop`` is set. Returns mpv's exit status.

    ``guard``, if given, runs alongside playback with a way to pause mpv.
    """
    dashboard = ui.enabled
    async with AsyncExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="lg-tv-play-")))
        ipc_path = directory / "mpv.sock"
        output = await stack.enter_async_context(PtyOutput()) if dashboard else None
        redirect = {"stdout": output.slave, "stderr": asyncio.subprocess.STDOUT} if output else {}
        try:
            proc = await asyncio.create_subprocess_exec(
                *command(movie, ipc_path, dashboard=dashboard, extra=extra), **redirect)
        except FileNotFoundError:
            raise RuntimeError("mpv is not installed.") from None
        finished = asyncio.Event()
        helpers = [asyncio.create_task(observe(ipc_path, ui, finished))]
        relay = None
        if output is not None:
            output.close_slave()  # mpv holds its own copy; EOF arrives when it exits.
            relay = asyncio.create_task(relay_output(output.reader, ui))
            helpers += [relay, asyncio.create_task(watch_spectrum(proc.pid, ui))]
        guarding = asyncio.create_task(guard(pauser(ipc_path))) if guard is not None else None
        exited = asyncio.create_task(proc.wait())
        stopped = asyncio.create_task(stop.wait())
        overdue = asyncio.create_task(exit_overdue(proc, finished))
        try:
            await asyncio.wait({exited, stopped, overdue}, return_when=asyncio.FIRST_COMPLETED)
            if overdue.done() and not exited.done():
                ui.notice(f"mpv did not exit within {EXIT_GRACE:g}s after playback ended; stopping it.")
        finally:
            stopped.cancel()
            overdue.cancel()
            if guarding is not None:  # Before anything else touches the TV.
                guarding.cancel()
                await asyncio.gather(guarding, return_exceptions=True)
            await stop_process(proc)
            ui.player_exit = proc.returncode
            # Let the output relay drain what mpv printed while exiting.
            if relay is not None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(relay), 1)
            for task in helpers:
                task.cancel()
            await asyncio.gather(*helpers, exited, stopped, overdue, return_exceptions=True)
        if overdue.done() and not overdue.cancelled() and ui.end_reason == "eof":
            return 0  # Played to the end; only mpv's exit hung.
        return proc.returncode
