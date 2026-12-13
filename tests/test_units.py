"""Pure logic: configuration, media classification, display planning, EDID parsing."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from conftest import TV_OUTPUT

from lg_tv_automation.config import Config, parse_config
from lg_tv_automation.display import (
    DisplayState,
    Output,
    actions,
    cadence_fits,
    choose_mode,
    desktop_state,
    edid_vendor,
    find_tv_connector,
    movie_state,
)
from lg_tv_automation.doctor import check_edid_override
from lg_tv_automation.media import _frame_rate, classify, probe, resolve_movie

# --- Config -------------------------------------------------------------------

def test_config_defaults_match_the_workstation():
    config = parse_config('[tv]\nhost = "10.0.0.5"\n')
    assert config.tv.host == "10.0.0.5" and config.display.output == "auto"
    assert config.input_app == "com.webos.app.hdmi1"
    movie_hdr = config.movie_profile(hdr=True)
    assert (movie_hdr.label, movie_hdr.icon, movie_hdr.picture_mode, movie_hdr.tru_motion, movie_hdr.game_features) == \
        ("Blu-ray Player", "bluray", "hdrFilmMaker", "cinemaClear", False)
    assert config.movie_profile(hdr=False).picture_mode == "filmMaker"
    desktop = config.desktop_profile()
    assert (desktop.picture_mode, desktop.tru_motion, desktop.game_features) == ("expert1", None, True)


def test_config_overrides_and_lists():
    config = parse_config('[tv]\nhost="h"\nsettle=0.5\n[movie]\ntru_motion="off"\n[mpv]\nargs=["--volume=50"]\n')
    assert config.tv.settle == .5 and config.movie.tru_motion == "off" and config.mpv.args == ("--volume=50",)


@pytest.mark.parametrize("text, error", [
    ('[tv]\nhots = "x"\n', "unknown key"),
    ('[tvv]\n', "unknown section"),
    ('[tv]\nport = "3001"\n', "must be a number"),
    ('[display]\nmatch_refresh = 1\n', "must be a bool"),
    ('[mpv]\nargs = "--fs"\n', "list of strings"),
])
def test_config_rejects_mistakes(text, error):
    with pytest.raises(ValueError, match=error):
        parse_config(text)


# --- Media --------------------------------------------------------------------

@pytest.mark.parametrize("stream, expected", [
    ({"color_transfer": "smpte2084"}, "HDR10"),
    ({"color_transfer": "arib-std-b67"}, "HLG"),
    ({"color_transfer": "bt709"}, "SDR"),
    # Explicit SDR transfer beats the BT.2020 + 10-bit heuristic.
    ({"color_transfer": "bt709", "color_primaries": "bt2020", "pix_fmt": "yuv420p10le"}, "SDR"),
    ({"color_primaries": "bt2020", "pix_fmt": "yuv420p10le"}, "HDR10"),
    ({"color_transfer": "unknown", "side_data_list": [{"side_data_type": "Mastering display metadata"}]}, "HDR10"),
    # Dolby Vision profile 5 has no PQ transfer tag at all.
    ({"pix_fmt": "yuv420p10le", "side_data_list": [{"side_data_type": "DOVI configuration record"}]}, "Dolby Vision"),
    ({"color_transfer": "smpte2084", "side_data_list": [{"side_data_type": "DOVI configuration record"}]}, "Dolby Vision"),
    ({}, "SDR"),
])
def test_classify(stream, expected):
    assert classify(stream) == expected


@pytest.mark.parametrize("stream, fps", [
    ({"avg_frame_rate": "24000/1001"}, 24000 / 1001),
    ({"avg_frame_rate": "0/0", "r_frame_rate": "25/1"}, 25.0),
    ({"avg_frame_rate": "90000/1"}, None),
    ({}, None),
])
def test_frame_rate(stream, fps):
    assert _frame_rate(stream) == fps


def test_probe_real_clips(clips):
    sdr, hdr = probe(clips["sdr25"]), probe(clips["hdr"])
    assert (sdr.width, sdr.height, sdr.fps, sdr.format, sdr.hdr) == (320, 180, 25.0, "SDR", False)
    assert (hdr.format, hdr.hdr, round(hdr.fps, 3)) == ("HDR10", True, 23.976)


def test_probe_rejects_cover_art_only_files(clips):
    with pytest.raises(RuntimeError, match="no video stream"):
        probe(clips["audio"])


def test_resolve_movie_picks_largest_video(tmp_path):
    (tmp_path / "sample.mkv").write_bytes(b"x" * 10)
    (tmp_path / "Movie.MKV").write_bytes(b"x" * 100)
    (tmp_path / "poster.jpg").write_bytes(b"x" * 1000)
    assert resolve_movie(tmp_path).name == "Movie.MKV"
    with pytest.raises(RuntimeError, match="not found"):
        resolve_movie(tmp_path / "missing.mkv")
    (tmp_path / "empty").mkdir()
    with pytest.raises(RuntimeError, match="No video"):
        resolve_movie(tmp_path / "empty")


# --- Display ------------------------------------------------------------------

OUTPUT = Output.from_kscreen(TV_OUTPUT)


@pytest.mark.parametrize("refresh, fps, fits", [
    (119.88, 23.976, True), (119.88, 24.0, True), (119.88, 29.97, True), (119.88, 59.94, True),
    (119.88, 60.0, True), (119.88, 25.0, False), (119.88, 50.0, False), (100.0, 25.0, True),
    (100.0, 50.0, True), (60.0, 23.976, False),
])
def test_cadence(refresh, fps, fits):
    assert cadence_fits(refresh, fps) is fits


def test_choose_mode_keeps_resolution_and_prefers_highest_refresh():
    assert choose_mode(OUTPUT, 23.976).id == "10"
    assert choose_mode(OUTPUT, 25.0).id == "11"
    assert choose_mode(OUTPUT, None).id == "10"
    assert choose_mode(OUTPUT, 7.0).id == "10"  # Nothing fits: stay put.


def test_movie_and_desktop_states():
    target = movie_state(OUTPUT, hdr=True, fps=50.0, match_refresh=True)
    assert target == DisplayState("11", True, True, 0)
    assert actions(OUTPUT, target) == ["output.HDMI-A-3.mode.11", "output.HDMI-A-3.hdr.enable", "output.HDMI-A-3.wcg.enable"]
    assert movie_state(OUTPUT, hdr=False, fps=50.0, match_refresh=False) == OUTPUT.state
    assert desktop_state(target, hdr=False) == DisplayState("11", False, False, 0)


def test_vrr_is_only_touched_when_the_output_has_a_policy():
    no_vrr = Output.from_kscreen({**TV_OUTPUT, "vrrPolicy": None})
    assert movie_state(no_vrr, hdr=False, fps=None, match_refresh=True).vrr_policy is None
    always = Output.from_kscreen({**TV_OUTPUT, "vrrPolicy": 1})
    assert actions(always, movie_state(always, hdr=False, fps=None, match_refresh=True)) == ["output.HDMI-A-3.vrrpolicy.never"]


EDID_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"


def test_edid_vendor():
    assert edid_vendor(EDID_HEADER + bytes([0x1E, 0x6D]) + bytes(118)) == "GSM"
    assert edid_vendor(b"junk") is None


def fake_drm(root: Path, connectors: dict[str, tuple[str, bytes]]) -> Path:
    for name, (status, edid) in connectors.items():
        (root / name).mkdir(parents=True)
        (root / name / "status").write_text(status + "\n")
        (root / name / "edid").write_bytes(edid)
    return root


def test_find_tv_connector_by_edid(tmp_path):
    lg = EDID_HEADER + bytes([0x1E, 0x6D]) + bytes(118)
    other = EDID_HEADER + bytes([0x10, 0xAC]) + bytes(118)
    drm = fake_drm(tmp_path, {"card1-HDMI-A-1": ("connected", other), "card1-DP-1": ("disconnected", b""),
                              "card2-HDMI-A-3": ("connected", lg)})
    assert find_tv_connector(drm) == "HDMI-A-3"
    assert find_tv_connector(fake_drm(tmp_path / "none", {"card1-DP-1": ("connected", other)})) is None


def test_edid_override_check(tmp_path):
    lg = EDID_HEADER + bytes([0x1E, 0x6D]) + bytes(118)
    drm = fake_drm(tmp_path / "drm", {"card2-HDMI-A-3": ("connected", lg)})
    firmware = tmp_path / "fw"
    (firmware / "edid").mkdir(parents=True)
    (firmware / "edid/tv.bin").write_bytes(lg)
    arg = "quiet drm.edid_firmware={}"
    assert check_edid_override(OUTPUT, "quiet", drm, firmware) is None
    stale = check_edid_override(OUTPUT, arg.format("HDMI-A-1:edid/tv.bin"), drm, firmware)
    assert stale.status == "fail" and "HDMI-A-1" in stale.detail and "edid-override.sh" in stale.fix
    assert check_edid_override(OUTPUT, arg.format("HDMI-A-3:edid/tv.bin"), drm, firmware).status == "ok"
    assert check_edid_override(OUTPUT, arg.format("edid/tv.bin"), drm, firmware).status == "ok"
    both = arg.format("HDMI-A-1:edid/tv.bin,HDMI-A-3:edid/tv.bin")
    assert check_edid_override(OUTPUT, both, drm, firmware).status == "ok"
    fake_drm(tmp_path / "drm", {"card1-HDMI-A-1": ("disconnected", b"")})
    assert check_edid_override(OUTPUT, arg.format("HDMI-A-3:edid/tv.bin"), drm, firmware).status == "warn"
    assert check_edid_override(OUTPUT, both, drm, firmware).status == "ok"
    (firmware / "edid/tv.bin").write_bytes(b"different")
    assert check_edid_override(OUTPUT, arg.format("HDMI-A-3:edid/tv.bin"), drm, firmware).status == "fail"


def test_config_dataclass_is_hashable_and_frozen():
    with pytest.raises(AttributeError):
        Config().tv.host = "x"  # type: ignore[misc]


def test_log_survives_a_closed_terminal():
    import os

    from lg_tv_automation.log import write_line
    read, write = os.pipe()
    os.close(read)
    stream = os.fdopen(write, "w")
    write_line(stream, "restoring…")  # EPIPE must not abort restoration.
    write_line(stream, "still restoring…")
    with pytest.raises(BrokenPipeError):
        stream.close()  # Only the buffered leftovers complain, at close.


def test_remote_keeps_only_the_newest_screenshots(tmp_path):
    from lg_tv_automation.remote import KEEP_SCREENSHOTS, save_image
    for index in range(KEEP_SCREENSHOTS + 5):
        save_image(b"\xff\xd8\xff" + bytes(8), tmp_path / f"20261213-1200{index:02d}")
    names = sorted(p.name for p in tmp_path.iterdir())
    assert len(names) == KEEP_SCREENSHOTS and names[0] == "20261213-120005.jpg"


def test_testcard_colour_maths_and_drawing():
    """scripts/testcard.py runs on the system python (cairo + Pango); its self-test checks PQ/HLG/BT.1886
    against published values and draws a small frame of each format."""
    system_python = Path(sys.base_prefix) / "bin/python3"
    script = Path(__file__).parents[1] / "scripts/testcard.py"
    probe = subprocess.run([str(system_python), "-c", "import cairo, gi"], capture_output=True)
    if probe.returncode:
        pytest.skip("system python3 lacks python3-cairo / python3-gobject")
    done = subprocess.run([str(system_python), str(script), "--self-test"], capture_output=True, text=True)
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr


def hdr_blob(eotf=2, max_mastering=0, min_mastering=0, max_cll=0, max_fall=0) -> bytes:
    import struct
    primaries = (35400, 14600, 8500, 39850, 6550, 2300, 15635, 16450)
    return struct.pack("<IBB8H4H", 0, eotf, 0, *primaries, max_mastering, min_mastering, max_cll, max_fall)


def test_hdr_infoframe_parsing():
    from lg_tv_automation import hdrmeta
    empty = hdrmeta.parse(hdr_blob())
    assert empty.eotf == "PQ" and not empty.has_metadata
    full = hdrmeta.parse(hdr_blob(max_mastering=1000, min_mastering=50, max_cll=1000, max_fall=180))
    assert full.has_metadata and full.min_mastering == 0.005
    assert full.describe() == "PQ, mastering 1000 nits, MaxCLL 1000, MaxFALL 180"


def test_doctor_reports_the_last_hdr_infoframe(sandbox):
    from lg_tv_automation import hdrmeta
    from lg_tv_automation.doctor import check_hdr_metadata
    assert check_hdr_metadata().status == "ok" and "not seen yet" in check_hdr_metadata().detail
    hdrmeta.record(hdrmeta.parse(hdr_blob()), Path("film.mkv"))
    assert check_hdr_metadata().status == "ok" and "KWin sends none" in check_hdr_metadata().detail
    hdrmeta.record(hdrmeta.parse(hdr_blob(max_mastering=4000, max_cll=3500)), Path("film.mkv"))
    check = check_hdr_metadata()
    assert check.status == "warn" and "mastering 4000 nits" in check.detail and check.fix
