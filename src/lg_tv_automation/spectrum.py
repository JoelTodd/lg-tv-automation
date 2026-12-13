"""Optional, read-only monitoring of this mpv process's audio stream."""
from __future__ import annotations

import asyncio
import json
import shutil
import time
from contextlib import asynccontextmanager, suppress
from itertools import pairwise

import numpy as np

from .dashboard import PlaybackUI

RATE = 24000
SIZE = 2048
HOP = 512  # Overlapping windows: ~47 updates/s without losing bass resolution.
BANDS = 24
EDGES = np.round(50 * (10000 / 50) ** (np.arange(BANDS + 1) / BANDS) * SIZE / RATE).astype(int)
WINDOW = np.hanning(SIZE)


def analyse(pcm: bytes) -> list[float]:
    """Hann-windowed FFT, 24 log-spaced bands from 50 Hz to 10 kHz, fixed -70..0 dBFS scale."""
    samples = np.frombuffer(pcm, dtype="<i2", count=SIZE) / 32768
    spectrum = np.abs(np.fft.rfft(samples * WINDOW)) * 4 / SIZE
    peaks = [spectrum[max(1, low):max(low + 1, high)].max() for low, high in pairwise(EDGES)]
    db = 20 * np.log10(np.maximum(peaks, 1e-9))
    return np.clip((db + 70) / 70, 0, 1).tolist()


@asynccontextmanager
async def child(*args: str):
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield proc
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
        await proc.wait()


async def audio_target(pid: int) -> tuple[int, str] | None:
    async def listing(kind):
        async with child("pactl", "--format=json", "list", kind) as proc:
            data, _ = await asyncio.wait_for(proc.communicate(), 2)
            if proc.returncode:
                return []
            result = json.loads(data)
            return result if isinstance(result, list) else []
    inputs = await listing("sink-inputs")
    stream = next((item for item in inputs if str(item.get("properties", {}).get("application.process.id")) == str(pid)), None)
    if stream is None and inputs:
        # Native PipeWire streams keep the PID on their client, not the node.
        clients = await listing("clients")
        owned = {str(item.get("index")) for item in clients
                 if str(item.get("properties", {}).get("application.process.id")) == str(pid)}
        stream = next((item for item in inputs if str(item.get("client")) in owned), None)
    if stream is None:
        return None
    sinks = await listing("sinks")
    sink = next((item for item in sinks if item.get("index") == stream.get("sink")), None)
    if sink is None:
        return None
    # Explicit sink monitor + stream index: never record a microphone or other apps.
    source = sink.get("monitor_source_name") or sink.get("monitor_source")
    if isinstance(stream.get("index"), int) and isinstance(source, str) and source.endswith(".monitor"):
        return stream["index"], source
    return None


async def capture(target: tuple[int, str], ui: PlaybackUI) -> None:
    index, source = target
    async with child("parec", f"--monitor-stream={index}", f"--device={source}",
                     "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1",
                     "--latency-msec=20", "--process-time-msec=10",
                     "--client-name=lg-tv-spectrum") as proc:
        pcm = await asyncio.wait_for(proc.stdout.readexactly(SIZE * 2), 2)
        while True:
            ui.update_spectrum(analyse(pcm), time.monotonic())
            ui.spectrum_status = "Live"
            following = await asyncio.wait_for(proc.stdout.readexactly(HOP * 2), 2)
            pcm = pcm[HOP * 2:] + following


async def watch_spectrum(pid: int, ui: PlaybackUI) -> None:
    recorder = None
    current = None
    if not shutil.which("pactl") or not shutil.which("parec"):
        ui.spectrum_status = "Audio monitor unavailable"
        return
    try:
        while True:
            try:
                target = await audio_target(pid)
            except (OSError, ValueError, TimeoutError, RuntimeError, AttributeError, TypeError):
                target = None
            if target != current or (recorder is not None and recorder.done()):
                if recorder is not None and recorder.done():
                    ui.spectrum_status = "Audio monitor unavailable"
                if recorder is not None:
                    recorder.cancel()
                    await asyncio.gather(recorder, return_exceptions=True)
                ui.update_spectrum([], time.monotonic())
                current = target
                recorder = asyncio.create_task(capture(target, ui)) if target is not None else None
            if target is None:
                ui.spectrum_status = "No monitorable audio stream"
            await asyncio.sleep(2)
    finally:
        if recorder is not None:
            recorder.cancel()
            await asyncio.gather(recorder, return_exceptions=True)
        ui.update_spectrum([], time.monotonic())
