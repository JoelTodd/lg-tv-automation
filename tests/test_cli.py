"""The installed command, the maintenance transport and (optionally) real mpv."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fakes.tv import ThreadedTV

from lg_tv_automation.cli import parse

ROOT = Path(__file__).parents[1]


def lg_tv_play(*args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", "from lg_tv_automation.cli import main; main()", *args],
                          capture_output=True, text=True, timeout=timeout, env=os.environ.copy())


def test_argument_parsing():
    args, mpv = parse(["movie.mkv", "--", "--start=10", "--sid=2"])
    assert args.movie == Path("movie.mkv") and mpv == ["--start=10", "--sid=2"]
    assert parse(["--doctor"])[0].doctor
    for bad in ([], ["--doctor", "movie.mkv"], ["--doctor", "--restore"], ["--restore", "--", "--fs"]):
        with pytest.raises(SystemExit):
            parse(bad)


def test_command_plays_and_reports(sandbox, clips):
    with ThreadedTV() as tv:
        sandbox.configure(tv.port)
        done = lg_tv_play(str(clips["hdr"]), "--", "--volume=10")
    assert done.returncode == 0, done.stderr
    assert "Closed · hdr.mkv" in done.stderr and "HDR10" in done.stderr
    assert sandbox.output["hdr"] is False and tv.picture_mode == "expert1"


@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGHUP"])
def test_signals_stop_playback_and_restore(sandbox, clips, monkeypatch, signal_name):
    """SIGHUP is what closing the terminal window sends mid-film."""
    import signal
    import time
    monkeypatch.setenv("FAKE_MPV_SECONDS", "30")
    with ThreadedTV() as tv:
        sandbox.configure(tv.port)
        proc = subprocess.Popen([sys.executable, "-c", "from lg_tv_automation.cli import main; main()",
                                 str(clips["sdr24"])], stderr=subprocess.PIPE, text=True, env=os.environ.copy())
        deadline = time.monotonic() + 10
        while tv.picture_mode != "filmMaker" and time.monotonic() < deadline:
            time.sleep(.05)
        time.sleep(.3)  # Into playback.
        proc.send_signal(getattr(signal, signal_name))
        _, stderr = proc.communicate(timeout=15)
    assert proc.returncode == 130, stderr
    assert sandbox.output["hdr"] is False and tv.picture_mode == "expert1" and tv.label == "HDMI 1"


def test_command_explains_missing_config(sandbox):
    done = lg_tv_play("whatever.mkv")
    assert done.returncode == 1 and "No configuration" in done.stderr


def test_doctor_reports_each_area(sandbox):
    with ThreadedTV() as tv:
        sandbox.configure(tv.port)
        done = lg_tv_play("--doctor")
    lines = done.stdout.splitlines()
    names = [line[2:16].strip() for line in lines if line[:1] in "✓!✗"]
    assert names[:2] == ["Tools", "Config"] and "Display" in names and "TV" in names and names[-1] == "Session"
    assert any(line.startswith("✓ TV") and "expert1" in line and "picture on screen" in line for line in lines), done.stdout


def test_doctor_catches_a_signal_without_a_picture(sandbox):
    from fakes.tv import FakeTV
    with ThreadedTV(FakeTV(picture=False)) as tv:
        sandbox.configure(tv.port)
        done = lg_tv_play("--doctor")
    assert done.returncode == 1
    assert any(line.startswith("✗ TV") and "shows no picture" in line for line in done.stdout.splitlines()), done.stdout


def remote(*args: str) -> dict:
    done = subprocess.run([sys.executable, "-m", "lg_tv_automation.remote", *args],
                          capture_output=True, text=True, timeout=20)
    return json.loads(done.stdout) if done.stdout else {"stderr": done.stderr, "status": done.returncode}


def test_remote_actions(sandbox):
    with ThreadedTV() as tv:
        sandbox.configure(tv.port)
        observed = remote("observe")
        pressed = remote("button", "DOWN", "--settle", "0")
        refused = remote("button", "HOME")
        launched = remote("launch", "com.webos.app.gameoptimizer", "--settle", "0")
        returned = remote("done", "--settle", "0")
    assert observed["ok"] and observed["action_applied"] is False and Path(observed["screenshot"]).suffix == ".jpg"
    assert pressed["action_applied"] is True and tv.buttons == ["DOWN"]
    assert refused["status"] == 2 and "must be one of" in refused["stderr"]
    assert launched["current_app"] == "com.webos.app.gameoptimizer"
    assert returned["current_app"] == "com.webos.app.hdmi1" and tv.app == "com.webos.app.hdmi1"


@pytest.mark.e2e
@pytest.mark.skipif(not shutil.which("mpv"), reason="mpv is not installed")
def test_real_mpv_headless(sandbox, clips, monkeypatch):
    """The real player, IPC protocol and our mpv.conf, with null video/audio output."""
    real = Path(shutil.which("mpv", path="/usr/bin:/usr/local/bin") or "")
    monkeypatch.setenv("PATH", f"{ROOT / 'tests/fakes/bin'}:{real.parent}:{os.environ['PATH']}")
    with ThreadedTV() as tv:
        sandbox.configure(tv.port, '[mpv]\nargs = ["--vo=null", "--ao=null", "--hwdec=no"]\n')
        done = lg_tv_play(str(clips["sdr25"]))
    assert done.returncode == 0, done.stderr
    assert "Playing" in done.stderr and "· eof" in done.stderr
    assert "320 × 180 · 25.000 fps · SDR · 100 Hz for 25 fps" in done.stderr


def run_in_terminal(command: list[str], *, columns: int = 80, lines: int = 24, timeout: float = 30) -> tuple[int, str]:
    """Run ``command`` attached to a pseudo-terminal of the given size; return (status, output)."""
    import fcntl
    import pty
    import select
    import struct
    import termios
    import time

    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))
    env = {**os.environ, "TERM": "xterm-256color"}
    proc = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True)
    os.close(slave)
    output, deadline = bytearray(), time.monotonic() + timeout
    while time.monotonic() < deadline:
        if select.select([master], [], [], .1)[0]:
            try:
                chunk = os.read(master, 65536)
            except OSError:  # EIO: every writer has gone.
                break
            if not chunk:
                break
            output += chunk
        elif proc.poll() is not None:
            break
    os.close(master)
    return proc.wait(5), output.decode(errors="replace")


def test_dashboard_in_a_terminal(sandbox, clips, monkeypatch):
    """The interactive path: alternate screen, live frames, PTY relay of mpv output, final report."""
    monkeypatch.setenv("FAKE_MPV_SECONDS", "1.2")
    with ThreadedTV() as tv:
        sandbox.configure(tv.port)
        status, output = run_in_terminal([sys.executable, "-m", "lg_tv_automation", str(clips["hdr"])])
    assert status == 0, output[-2000:]
    assert output.count("\x1b[?1049h") == 1 and output.count("\x1b[?1049l") == 1
    screen, report = (re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", part) for part in output.split("\x1b[?1049l"))
    assert "AUDIO SPECTRUM" in screen and "RESTORING" in screen
    assert "Closed · hdr.mkv" in report and "HDR10" in report
    # mpv's own output is relayed into the report, never drawn over the dashboard.
    assert "[fake-mpv] started" in report.split("DIAGNOSTICS")[1]
