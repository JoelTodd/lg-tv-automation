"""The SSAP client and TV profile sequence against the simulated TV."""

from __future__ import annotations

import asyncio
import stat
import time

import pytest
from fakes.tv import CLIENT_KEY, FakeTV

from lg_tv_automation.config import Config, client_key_path
from lg_tv_automation.tv import TvController
from lg_tv_automation.webos import WebOSClient, WebOSError

CONFIG = Config()


def run(tv: FakeTV, scenario, settle: float = 0):
    """Connect a controller to ``tv`` and run ``scenario(controller)``."""
    async def main():
        async with tv:
            client = WebOSClient("127.0.0.1", client_key_path(), port=tv.port, tls=False)
            await client.connect()
            try:
                return await scenario(TvController(client, "HDMI_1", settle=settle))
            finally:
                await client.close()
    return asyncio.run(main())


def hidden_order(tv: FakeTV) -> list[str]:
    return [next(iter(call["settings"])) for call in tv.luna_calls if call["category"] == "other"]


def test_pairing_prompt_saves_key_privately(sandbox):
    client_key_path().unlink()
    tv = FakeTV()
    run(tv, lambda controller: controller.client.current_app())
    assert client_key_path().read_text().strip() == CLIENT_KEY
    assert stat.S_IMODE(client_key_path().stat().st_mode) == 0o600


def test_errors_timeouts_and_disconnects(sandbox):
    tv = FakeTV(fail_uris={"tv/executeOneShot"}, silent_uris={"audio/getVolume"})

    async def scenario(controller):
        client = controller.client
        with pytest.raises(WebOSError, match="injected failure"):
            await client.request("tv/executeOneShot")
        with pytest.raises(WebOSError, match=r"within 0\.2s"):
            await client.request("audio/getVolume", timeout=.2)
        pending = asyncio.create_task(client.request("audio/getVolume", timeout=5))
        await asyncio.sleep(.05)
        await tv.stop()  # Server goes away mid-request: fail now, not after 5 s.
        with pytest.raises(WebOSError, match="closed"):
            await asyncio.wait_for(pending, 1)
        await tv.start()

    run(tv, scenario)


def test_buttons_use_the_pointer_socket(sandbox):
    tv = FakeTV()

    async def scenario(controller):
        await controller.client.button("DOWN")
        await controller.client.button("ENTER")
        await asyncio.sleep(.05)

    run(tv, scenario)
    assert tv.buttons == ["DOWN", "ENTER"]


def test_movie_profile_from_desktop(sandbox):
    tv = FakeTV()
    result = run(tv, lambda c: c.apply(CONFIG.movie_profile(hdr=True)))
    assert result.errors == [] and result.warnings == []
    assert (tv.label, tv.icon, tv.picture_mode, tv.motion["hdrFilmMaker"]) == ("Blu-ray Player", "bluray", "hdrFilmMaker", "cinemaClear")
    assert tv.game_features() == "off"
    # Disabling: master switch after ALLM/VRR, 4:4:4 last; written once.
    assert hidden_order(tv) == ["gameOptimization", "enableALLM", "gameMode", "444BypassHDMI1"]
    # The SSAP system path is tried first and is enough.
    assert not [c for c in tv.luna_calls if c["category"] != "other" and "pictureMode" in c["settings"]]


def test_desktop_profile_enables_master_switch_first(sandbox):
    tv = FakeTV(label="Blu-ray Player", icon="bluray", picture_mode="hdrFilmMaker")
    result = run(tv, lambda c: c.apply(CONFIG.desktop_profile()))
    assert result.errors == []
    assert (tv.label, tv.picture_mode, tv.game_features()) == ("HDMI 1", "expert1", "on")
    assert hidden_order(tv)[:4] == ["gameMode", "gameOptimization", "enableALLM", "444BypassHDMI1"]


def test_already_satisfied_profile_needs_one_hidden_batch(sandbox):
    tv = FakeTV()
    run(tv, lambda c: c.apply(CONFIG.desktop_profile()))
    assert len(hidden_order(tv)) == 4
    assert "com.webos.service.eim/setDeviceInfo" not in tv.uris()
    assert not [c for c in tv.luna_calls if c["category"] != "other"]


def test_picture_mode_falls_back_to_the_next_write_path(sandbox):
    tv = FakeTV(ignore_picture_paths={"system"})
    result = run(tv, lambda c: c.apply(CONFIG.movie_profile(hdr=False)))
    assert result.errors == [] and tv.picture_mode == "filmMaker"
    assert any(c["category"] == "picture" and "pictureMode" in c["settings"] for c in tv.luna_calls)


@pytest.mark.parametrize("profile", ["movie", "desktop"])
def test_waits_out_hdmi_renegotiation_before_picture_writes(sandbox, profile):
    """Like the real C4: 4:4:4 loads a remembered mode, Game Optimizer drops HDMI, writes during the drop are undone."""
    start = {"other": {"gameOptimization": "on", "444BypassHDMI1": "on"}, "picture_mode": "expert1"} \
        if profile == "movie" else {"other": {"gameOptimization": "off", "444BypassHDMI1": "off"},
                                    "picture_mode": "filmMaker", "label": "Blu-ray Player", "icon": "bluray"}
    tv = FakeTV(renegotiation=(.05, .15), memory={"on": "filmMaker", "off": "expert1"}, **start)  # Both wrong.
    target = CONFIG.movie_profile(hdr=False) if profile == "movie" else CONFIG.desktop_profile()
    result = run(tv, lambda c: c.apply(target), settle=.3)
    assert result.errors == [] and tv.signal
    assert tv.picture_mode == target.picture_mode
    assert tv.memory[tv._pass_through()] == target.picture_mode  # Written after the signal returned, so it sticks.


def test_no_renegotiation_costs_only_the_settle_window(sandbox):
    tv = FakeTV()
    t = time.monotonic()
    result = run(tv, lambda c: c.apply(CONFIG.desktop_profile()), settle=.2)
    assert result.errors == [] and .2 <= time.monotonic() - t < 1


def test_unsettable_picture_mode_is_a_critical_failure(sandbox):
    tv = FakeTV(ignore_picture_paths={"current-app", "system", "per-input"})
    result = run(tv, lambda c: c.apply(CONFIG.movie_profile(hdr=False)))
    assert any(w.startswith("Picture mode failed") for w in result.warnings)
    assert any(e.startswith("Final check failed") for e in result.errors)


def test_drift_after_hidden_writes_is_repaired_once(sandbox):
    tv = FakeTV(drift_to="expert1")  # Next hidden write silently resets the mode.
    result = run(tv, lambda c: c.apply(CONFIG.movie_profile(hdr=False)))
    assert result.errors == []
    assert (tv.picture_mode, tv.motion["filmMaker"], tv.game_features()) == ("filmMaker", "cinemaClear", "off")


def test_wrong_app_in_front_is_replaced_by_hdmi(sandbox):
    tv = FakeTV(app="com.webos.app.home")
    result = run(tv, lambda c: c.apply(CONFIG.desktop_profile()))
    assert result.errors == [] and tv.app == "com.webos.app.hdmi1"


def test_relabel_failure_is_critical(sandbox):
    tv = FakeTV(fail_uris={"com.webos.service.eim/setDeviceInfo"})
    result = run(tv, lambda c: c.apply(CONFIG.movie_profile(hdr=False)))
    assert any(e.startswith("Input classification failed") for e in result.errors)


def test_picture_measurement_tells_a_picture_from_none():
    from fakes.tv import BLACK_JPEG, DESKTOP_JPEG

    from lg_tv_automation.tv import image_stats, is_picture
    assert is_picture(*image_stats(DESKTOP_JPEG))
    assert not is_picture(*image_stats(BLACK_JPEG))
    assert not is_picture(0.1, 3.1) and is_picture(24.3, 25.6)  # Measured on the C4.


def test_signal_without_picture_is_a_critical_failure(sandbox):
    """The October case: hdmiSignalExist true, screen showing No Signal."""
    tv = FakeTV(picture=False)
    result = run(tv, lambda c: c.apply(CONFIG.movie_profile(hdr=False)))
    assert any("reports an HDMI_1 signal but shows no picture" in e for e in result.errors)


def test_blackout_is_detected_before_the_signal_flag_drops(sandbox, monkeypatch):
    """The screen goes black at once; hdmiSignalExist only drops later. The picture check must not be fooled."""
    monkeypatch.setattr("lg_tv_automation.tv.SIGNAL_TIMEOUT", 3)
    tv = FakeTV(renegotiation=(.4, .2), other={"gameOptimization": "on", "444BypassHDMI1": "on"})
    started = time.monotonic()
    result = run(tv, lambda c: c.apply(CONFIG.movie_profile(hdr=False)), settle=.15)
    assert result.errors == [] and tv.signal and tv.showing_picture
    assert time.monotonic() - started >= .6  # Waited for the signal to drop and return.


def test_subscriptions_push_changes(sandbox):
    tv = FakeTV()

    async def scenario(controller):
        stream = controller.client.subscribe("settings/getSystemSettings", {"category": "picture", "keys": ["pictureMode"]})
        first = await anext(stream)
        tv.change(.05, picture_mode="vivid")
        second = await asyncio.wait_for(anext(stream), 2)
        await stream.aclose()
        return first["settings"]["pictureMode"], second["settings"]["pictureMode"]

    assert run(tv, scenario) == ("expert1", "vivid")


def test_connect_retries_a_tv_that_refuses_for_a_moment(sandbox, monkeypatch):
    monkeypatch.setattr("lg_tv_automation.webos.CONNECT_RETRY_DELAY", .1)

    async def main():
        tv = FakeTV()
        await tv.start()
        port = tv.port
        await tv.stop()  # Refusing connections...
        client = WebOSClient("127.0.0.1", client_key_path(), port=port, tls=False)
        with pytest.raises(WebOSError, match="ConnectionRefusedError"):
            await client.connect(attempts=1)
        later = FakeTV()

        async def come_back():
            await asyncio.sleep(.05)
            await later.start(port)

        restart = asyncio.create_task(come_back())
        await client.connect()  # ...then accepting them again.
        assert await client.current_app() == "com.webos.app.hdmi1"
        await client.close()
        await restart
        await later.stop()

    asyncio.run(main())
