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
from contextlib import AsyncExitStack, suppress
from importlib import resources
from pathlib import Path

from .dashboard import PROPERTIES, PlaybackUI
from .spectrum import watch_spectrum

PROFILE = resources.files(__package__).joinpath("mpv.conf")
DASHBOARD_ARGS = ("--terminal=yes", "--msg-level=all=warn", "--msg-color=no", "--term-status-msg=")
QUIT_BY_USER = 4  # mpv's exit status for Ctrl+C / signals.


def command(movie: Path, ipc: Path, *, dashboard: bool, extra: list[str]) -> list[str]:
    return ["mpv", f"--include={PROFILE}", f"--input-ipc-server={ipc}",
            *(DASHBOARD_ARGS if dashboard else ()), *extra, "--", str(movie)]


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


async def observe(ipc: Path, ui: PlaybackUI) -> None:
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
    except (OSError, TimeoutError) as err:
        ui.notice(f"Player telemetry unavailable: {err or type(err).__name__}")
    finally:
        ui.telemetry = "Unavailable"
        if writer is not None:
            writer.close()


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


async def play(movie: Path, extra: list[str], ui: PlaybackUI, stop: asyncio.Event) -> int:
    """Play until mpv exits or ``stop`` is set. Returns mpv's exit status."""
    dashboard = ui.enabled
    async with AsyncExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="lg-tv-play-")))
        ipc = directory / "mpv.sock"
        output = await stack.enter_async_context(PtyOutput()) if dashboard else None
        redirect = {"stdout": output.slave, "stderr": asyncio.subprocess.STDOUT} if output else {}
        try:
            proc = await asyncio.create_subprocess_exec(
                *command(movie, ipc, dashboard=dashboard, extra=extra), **redirect)
        except FileNotFoundError:
            raise RuntimeError("mpv is not installed.") from None
        helpers = [asyncio.create_task(observe(ipc, ui))]
        if output is not None:
            output.close_slave()  # mpv holds its own copy; EOF arrives when it exits.
            helpers.append(asyncio.create_task(relay_output(output.reader, ui)))
            helpers.append(asyncio.create_task(watch_spectrum(proc.pid, ui)))
        exited = asyncio.create_task(proc.wait())
        stopped = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait({exited, stopped}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopped.cancel()
            await stop_process(proc)
            # Let the output relay drain what mpv printed while exiting.
            for task in helpers[1:2]:
                with suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(task), 1)
            for task in helpers:
                task.cancel()
            await asyncio.gather(*helpers, exited, stopped, return_exceptions=True)
        ui.player_exit = proc.returncode
        return proc.returncode
