"""Whole playback sessions against the simulated TV, KScreen and mpv."""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import play
from fakes.tv import FakeTV

from lg_tv_automation.display import DisplayState
from lg_tv_automation.session import save_baseline, session_lock, state_path


def desktop_ok(sandbox, tv: FakeTV) -> None:
    """Everything is back to the desktop profile."""
    out = sandbox.output
    assert (out["currentModeId"], out["hdr"], out["wcg"], out["vrrPolicy"]) == ("10", False, False, 0)
    assert (tv.app, tv.label, tv.icon, tv.picture_mode, tv.signal) == ("com.webos.app.hdmi1", "HDMI 1", "HDMI_1", "expert1", True)
    assert tv.game_features() == "on"
    assert not state_path().exists()


def test_sdr_movie_prepares_and_restores(sandbox, clips, tmp_path, monkeypatch):
    seen = {}

    async def scenario():
        async with FakeTV() as tv:
            monkeypatch.setenv("FAKE_MPV_ARGS", str(tmp_path / "argv.json"))
            result, ui = await play(sandbox, tv, clips["sdr24"])
            seen["argv"] = json.loads((tmp_path / "argv.json").read_text())
            return result, ui, tv

    result, ui, tv = asyncio.run(scenario())
    assert result == 0
    assert ui.media.format == "SDR" and ui.media.fps == 24
    argv = seen["argv"]
    assert argv[0].startswith("--include=") and argv[0].endswith("mpv.conf")
    assert argv[-2:] == ["--", str(clips["sdr24"])]
    # Movie profile was applied (Blu-ray classification, filmMaker, Cinematic Movement) ...
    assert ("com.webos.service.eim/setDeviceInfo", {"id": "HDMI_1", "icon": "bluray.png", "label": "Blu-ray Player"}) in tv.requests
    assert tv.motion["filmMaker"] == "cinemaClear"
    assert set(tv.tone_mapping.values()) == {"on"}  # SDR leaves HDR tone mapping alone.
    # ... and everything was restored. 24 fps fits 119.88 Hz: no mode change, SDR: no HDR toggle.
    desktop_ok(sandbox, tv)
    assert sandbox.kscreen_changes() == []


def test_hdr_movie_toggles_hdr_and_wcg_in_one_call(sandbox, clips):
    async def scenario():
        async with FakeTV() as tv:
            return *(await play(sandbox, tv, clips["hdr"])), tv

    result, ui, tv = asyncio.run(scenario())
    assert result == 0 and ui.media.format == "HDR10"
    assert sandbox.kscreen_changes() == [
        ["output.HDMI-A-3.hdr.enable", "output.HDMI-A-3.wcg.enable"],
        ["output.HDMI-A-3.hdr.disable", "output.HDMI-A-3.wcg.disable"],
    ]
    assert ("settings/setSystemSettings", {"category": "picture", "settings": {"pictureMode": "hdrFilmMaker"}}) in tv.requests
    assert tv.tone_mapping == {"expert1": "on", "filmMaker": "on", "hdrFilmMaker": "HGIG"}  # Per mode: desktop untouched.
    desktop_ok(sandbox, tv)


def test_25fps_switches_to_100hz_and_back(sandbox, clips):
    async def scenario():
        async with FakeTV() as tv:
            return *(await play(sandbox, tv, clips["sdr25"])), tv

    result, ui, tv = asyncio.run(scenario())
    assert result == 0
    assert ui.display_note == "100 Hz for 25 fps"
    assert sandbox.kscreen_changes() == [["output.HDMI-A-3.mode.11"], ["output.HDMI-A-3.mode.10"]]
    desktop_ok(sandbox, tv)


def test_refresh_matching_can_be_disabled(sandbox, clips):
    async def scenario():
        async with FakeTV() as tv:
            return await play(sandbox, tv, clips["sdr25"], extra_config="match_refresh = false\n")

    assert asyncio.run(scenario())[0] == 0
    assert sandbox.kscreen_changes() == []


def test_stop_during_playback_returns_130_and_restores(sandbox, clips, monkeypatch):
    monkeypatch.setenv("FAKE_MPV_SECONDS", "30")

    async def scenario():
        async with FakeTV() as tv:
            result, _ = await play(sandbox, tv, clips["hdr"], stop_after=.8)
            return result, tv

    result, tv = asyncio.run(scenario())
    assert result == 130
    desktop_ok(sandbox, tv)


def test_mpv_ignoring_sigterm_is_killed(sandbox, clips, monkeypatch):
    monkeypatch.setenv("FAKE_MPV_SECONDS", "30")
    monkeypatch.setenv("FAKE_MPV_STUBBORN", "1")
    monkeypatch.setattr("lg_tv_automation.player.stop_process.__kwdefaults__", {"grace": .2})

    async def scenario():
        async with FakeTV() as tv:
            result, _ = await play(sandbox, tv, clips["sdr24"], stop_after=.6)
            return result, tv

    result, tv = asyncio.run(scenario())
    assert result == 130
    desktop_ok(sandbox, tv)


def test_stop_during_connection_changes_nothing(sandbox, clips, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MPV_ARGS", str(tmp_path / "argv.json"))

    async def scenario():
        async with FakeTV() as tv:
            result, _ = await play(sandbox, tv, clips["hdr"], stop_after=0)
            return result, tv

    result, tv = asyncio.run(scenario())
    assert result == 130
    assert not (tmp_path / "argv.json").exists()
    assert sandbox.kscreen_changes() == [] and tv.luna_calls == [] and tv.app == "com.webos.app.hdmi1"


def test_mpv_failure_is_reported_and_restored(sandbox, clips, monkeypatch):
    monkeypatch.setenv("FAKE_MPV_EXIT", "2")

    async def scenario():
        async with FakeTV() as tv:
            result, ui = await play(sandbox, tv, clips["sdr24"])
            return result, ui, tv

    result, ui, tv = asyncio.run(scenario())
    assert result == 2
    assert any("mpv exited with status 2" in e.message for e in ui.events)
    desktop_ok(sandbox, tv)


def test_unreadable_media_touches_nothing(sandbox, clips):
    async def scenario():
        async with FakeTV() as tv:
            with pytest.raises(RuntimeError, match="Cannot"):
                await play(sandbox, tv, clips["audio"])
            return tv

    tv = asyncio.run(scenario())
    assert tv.connections == 0 and sandbox.kscreen_changes() == []


def test_unreachable_tv_leaves_display_alone(sandbox, clips):
    async def scenario():
        tv = await FakeTV().start()
        await tv.stop()  # Port now refuses connections.
        return await play(sandbox, tv, clips["hdr"])

    result, ui = asyncio.run(scenario())
    assert result == 1
    assert sandbox.kscreen_changes() == []
    assert any("Cannot reach the TV" in e.message for e in ui.events)


def test_critical_tv_failure_stops_before_playback_and_restores(sandbox, clips, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MPV_ARGS", str(tmp_path / "argv.json"))

    async def scenario():
        async with FakeTV(signal_after_launch=False) as tv:
            original = tv._respond

            def lose_signal(uri, payload):  # HDMI signal vanishes once the movie profile is set.
                if uri == "com.webos.service.eim/setDeviceInfo" and payload["label"] == "Blu-ray Player":
                    tv.signal = False
                elif uri == "com.webos.service.eim/setDeviceInfo":
                    tv.signal = True
                return original(uri, payload)

            tv._respond = lose_signal
            result, ui = await play(sandbox, tv, clips["hdr"])
            return result, ui, tv

    result, ui, tv = asyncio.run(scenario())
    assert result == 1
    assert not (tmp_path / "argv.json").exists()
    assert any("signal" in e.message for e in ui.events)
    desktop_ok(sandbox, tv)


def test_display_restore_failure_keeps_recovery_state(sandbox, clips, monkeypatch):
    async def scenario():
        async with FakeTV() as tv:
            original = tv._respond

            def break_kscreen(uri, payload):  # KScreen starts failing during playback.
                if uri == "com.webos.service.eim/setDeviceInfo" and payload["label"] == "Blu-ray Player":
                    monkeypatch.setenv("FAKE_KSCREEN_FAIL", "1")
                return original(uri, payload)

            tv._respond = break_kscreen
            return await play(sandbox, tv, clips["hdr"])

    result, _ = asyncio.run(scenario())
    assert result == 1
    assert sandbox.output["hdr"] is True
    saved = json.loads(state_path().read_text())
    assert saved["output"] == "HDMI-A-3" and saved["baseline"]["mode_id"] == "10"


def test_next_session_recovers_unrestored_baseline(sandbox, clips):
    # A previous run was SIGKILLed while at 100 Hz with HDR on.
    save_baseline("HDMI-A-3", DisplayState("10", False, False, 0))
    sandbox.set_output(currentModeId="11", hdr=True, wcg=True)

    async def scenario():
        async with FakeTV() as tv:
            return *(await play(sandbox, tv, clips["sdr24"])), tv

    result, ui, tv = asyncio.run(scenario())
    assert result == 0
    assert any("unrestored earlier session" in e.message for e in ui.events)
    desktop_ok(sandbox, tv)


def test_restore_command(sandbox):
    from lg_tv_automation.config import load_config
    from lg_tv_automation.dashboard import PlaybackUI
    from lg_tv_automation.session import restore_desktop

    save_baseline("HDMI-A-3", DisplayState("10", False, False, 0))
    sandbox.set_output(currentModeId="11", hdr=True, wcg=True)

    async def scenario():
        async with FakeTV(picture_mode="hdrFilmMaker", label="Blu-ray Player", icon="bluray") as tv:
            sandbox.configure(tv.port)
            async with PlaybackUI(sandbox.root, dashboard=False) as ui:
                return await restore_desktop(load_config(), ui), tv

    result, tv = asyncio.run(scenario())
    assert result == 0
    desktop_ok(sandbox, tv)


def test_concurrent_sessions_are_refused(sandbox, clips):
    async def scenario():
        async with FakeTV() as tv:
            with session_lock(), pytest.raises(RuntimeError, match="Another"):
                await play(sandbox, tv, clips["sdr24"])
            return tv

    assert asyncio.run(scenario()).connections == 0



def test_display_settings_lost_in_the_hdmi_renegotiation_are_reapplied(sandbox, clips):
    async def scenario():
        tv = FakeTV(renegotiation=(.02, .05), on_drop=lambda: sandbox.set_output(hdr=False, wcg=False))
        async with tv:
            return await play(sandbox, tv, clips["hdr"], settle=.15)

    result, ui = asyncio.run(scenario())
    assert result == 0
    assert any("reapplied" in e.message for e in ui.events)
    assert sandbox.kscreen_changes()[-2] == ["output.HDMI-A-3.hdr.enable", "output.HDMI-A-3.wcg.enable"]


def test_mpv_hanging_after_playback_is_stopped_and_counts_as_played(sandbox, clips, monkeypatch):
    """The Vulkan Video shutdown deadlock: mpv finishes the file, then never exits."""
    monkeypatch.setenv("FAKE_MPV_HANG", "1")
    monkeypatch.setattr("lg_tv_automation.player.EXIT_GRACE", .2)
    monkeypatch.setattr("lg_tv_automation.player.stop_process.__kwdefaults__", {"grace": .2})

    async def scenario():
        async with FakeTV() as tv:
            result, ui = await play(sandbox, tv, clips["sdr24"])
            return result, ui, tv

    result, ui, tv = asyncio.run(asyncio.wait_for(scenario(), 10))
    assert result == 0
    assert any("did not exit" in e.message for e in ui.events)
    desktop_ok(sandbox, tv)


def test_guard_pauses_through_a_mid_film_hdmi_drop_and_repairs_the_reload(sandbox, clips, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MPV_SECONDS", ".8")
    monkeypatch.setenv("FAKE_MPV_COMMANDS", str(tmp_path / "commands"))

    async def scenario():
        async with FakeTV() as tv:
            def start(uri):  # The guard has started watching: playback is under way.
                if uri == "settings/getSystemSettings":
                    tv.hiccup(after=.1, duration=.2, reload="expert1")
            tv.on_subscribe = start
            result, ui = await play(sandbox, tv, clips["sdr24"])
            return result, ui, tv

    result, ui, tv = asyncio.run(scenario())
    assert result == 0
    commands = [json.loads(line) for line in (tmp_path / "commands").read_text().splitlines()]
    assert ["set_property", "pause", True] in commands and commands[-1] == ["set_property", "pause", False]
    messages = " | ".join(e.message for e in ui.events)
    assert "lost the picture; paused" in messages and "resumed playback" in messages
    assert "restoring filmMaker" in messages
    assert ("settings/setSystemSettings", {"category": "picture", "settings": {"pictureMode": "filmMaker"}}) in tv.requests[-40:]
    desktop_ok(sandbox, tv)


def test_guard_keeps_a_picture_change_made_with_the_remote(sandbox, clips, monkeypatch):
    monkeypatch.setenv("FAKE_MPV_SECONDS", ".8")

    async def scenario():
        async with FakeTV() as tv:
            tv.on_subscribe = lambda uri: tv.change(.1, picture_mode="vivid") if "Settings" in uri else None
            result, ui = await play(sandbox, tv, clips["sdr24"])
            return result, ui, tv

    result, ui, tv = asyncio.run(scenario())
    assert result == 0
    assert any("Picture changed to vivid/" in e.message and "keeping it" in e.message for e in ui.events)
    writes = [p for uri, p in tv.requests if uri == "settings/setSystemSettings"]
    assert {"category": "picture", "settings": {"pictureMode": "filmMaker"}} in writes  # Profile setup only...
    assert writes.count({"category": "picture", "settings": {"pictureMode": "filmMaker"}}) == 1  # ...no fight.


def test_hdr_playback_records_the_infoframe_sdr_does_not(sandbox, clips, monkeypatch):
    from lg_tv_automation import hdrmeta
    seen = hdrmeta.HdrInfoframe("PQ", 1000, 0.005, 1000, 180)
    reads = []
    monkeypatch.setattr(hdrmeta, "read", lambda connector: reads.append(connector) or seen)

    async def scenario(clip):
        async with FakeTV() as tv:
            return await play(sandbox, tv, clips[clip])

    assert asyncio.run(scenario("sdr24"))[0] == 0 and reads == [] and hdrmeta.last() is None
    result, ui = asyncio.run(scenario("hdr"))
    assert result == 0 and reads == ["HDMI-A-3"]
    assert hdrmeta.last()[0] == seen
    assert any("KWin now passes HDR metadata" in m for m in ui.messages)
