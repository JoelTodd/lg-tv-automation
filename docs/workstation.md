# Workstation baseline

Current as of 13 December 2026. `lg-tv-play --doctor` checks the parts marked ✔︎.

| | |
| --- | --- |
| OS | Fedora 44 KDE, Plasma/KWin 6.8.4 (Wayland), kernel 7.3 |
| GPU | NVIDIA RTX 4070 Ti, driver 620.85 (open modules). KWin and mpv render on it |
| iGPU | AMD Radeon 610M (Ryzen 7 9800X3D), enabled in firmware since 2 Dec 2026, unused (disabling it in the BIOS is fine) |
| TV ✔︎ | LG OLED55C45LA (C4, 2024), webOS 24, firmware 23.30 (Dec 2026); webOS input `HDMI_1` |
| Output ✔︎ | KScreen `HDMI-A-1` or `HDMI-A-3` depending on boot (see below), found by EDID |
| Desktop ✔︎ | 3840×2160 @ 119.88 Hz, SDR, scale 2.5; TV *Expert* (`expert1`), game features on |
| Player | mpv 0.41 (`vo=gpu-next`, Vulkan), FFmpeg 8.1 |

## EDID override ✔︎

A patched EDID removes the HDMI Forum ALLM and VRR advertisements and keeps
everything else (HDR static metadata, BT.2020 colorimetry, timings). Without
it, the TV can be pushed into its low-latency game path. Combined with the
Blu-ray input classification, movies keep the full picture processing chain.
Disabling WCG instead would degrade HDR, so don't.

| File | SHA-256 |
| --- | --- |
| [`assets/edid/lg-tv-sscr2-no-allm-vrr.bin`](../assets/edid/lg-tv-sscr2-no-allm-vrr.bin) (installed in `/usr/lib/firmware/edid/`) | `556231a8…ee676d3` |
| [`assets/edid/lg-tv-sscr2-original.bin`](../assets/edid/lg-tv-sscr2-original.bin) (the TV's own) | `c5bd1e2b…b376077426` |

The kernel argument names connectors, and the TV's name isn't stable: DRM
numbers HDMI connectors across GPUs in the order the drivers register. When
nvidia-drm comes first the TV is `HDMI-A-1`; when amdgpu (the iGPU) comes
first it is `HDMI-A-3`, and both orders have happened. So the argument covers
both, and the spare entry lands on an unused iGPU port:
`drm.edid_firmware=HDMI-A-1:edid/lg-tv-sscr2-no-allm-vrr.bin,HDMI-A-3:edid/lg-tv-sscr2-no-allm-vrr.bin`.
[`scripts/edid-override.sh`](../scripts/edid-override.sh) (run with sudo,
then reboot) sets it and puts the file in the initramfs. The doctor compares
the live EDID with the firmware file, and warns when the argument names only
one connector on a two-GPU machine.

With the override active, KScreen reports no VRR policy. Without it, it
reports `vrrPolicy` (set to *never*), and lg-tv-play sets VRR to *never* for
movies either way.

## TV behaviour (firmware 23.30, verified 13 Dec 2026)

Checked on screen with the remote in each state, with the EDID override active:

| State | Picture | Game Optimiser | VRR | Low Latency | 4:4:4 Pass Through |
| --- | --- | --- | --- | --- | --- |
| Desktop | Expert (Bright space, daytime) | on | off (not advertised to the PC) | on (input lag *Boost*) | on |
| SDR movie | FILMMAKER | off | off | off | off |
| HDR movie | HDR FILMMAKER (Dynamic Tone Mapping HGIG) | off | off | off | off |

Inside HDR FILMMAKER on HDMI 1 (set by hand for accuracy, dark-room viewing,
15 Dec 2026; lg-tv-play doesn't write these): OLED Pixel Brightness 100,
contrast 100, black level 50, colour 50, tint 0, sharpness 0, Warm 50,
colour gamut Auto, Peak Brightness High, Super Resolution, Smooth Gradation,
both noise reductions and AI Picture Pro/AI Brightness/AI Genre/Expression
Enhancer off, Real Cinema on. TruMotion stays Cinematic Movement (lg-tv-play
sets it). SDR FILMMAKER on HDMI 1 hasn't had this pass.

Measured: only the Game Optimizer switch makes the TV renegotiate HDMI
(signal down ~0.75–3.1 s after the write). KWin sees that as the output and
HDMI audio sink unplugging for ~1.2 s, and keeps the mode/HDR settings when it
comes back. 4:4:4 Pass Through switches the TV between two remembered picture
modes (it also remembers per dynamic range, and reset TruMotion when 4:4:4
changed mid-film). The SSAP system picture-mode write applies in ~0.1 s; the
Luna current-app and per-input writes often don't take.

The settings API reads a database, not the screen (see
[architecture](architecture.md#what-the-tv-reports-vs-what-it-shows)):
during a renegotiation it reports intermediate picture modes, its signal flag
lags the screen by ~0.7 s and is never pushed to subscribers, and the hidden
switches can't be read at all. Screenshots go black within 0.1 s of a Game
Optimizer write and always come back full size (~62 KB, ~0.35 s). The
websocket occasionally refuses or ignores a connection (once an 8 s hang);
connecting retries with a 2 s limit per attempt. The HDMI settings menu also
offers *Dolby Vision PC*, which nothing on Linux can drive yet.

## HDR tone mapping (calibrated 13 Dec 2026)

- KDE HDR calibration with the TV in HDR FILMMAKER + HGIG: peak **980 nits**
  (970 still faintly visible), paper white **203** (BT.2408). Stored by KWin
  as `maxPeakBrightnessOverride`/`sdrBrightness` in
  `~/.config/kwinoutputconfig.json`; the C4's EDID has no luminance values.
- KWin's HDR infoframe is always PQ with zero mastering/MaxCLL values,
  whatever mpv sends (read from the connector's `HDR_OUTPUT_METADATA`). So
  the TV can't tone-map per film: mpv does it once (BT.2390, static, see
  mpv.conf) and the TV runs HGIG. Every HDR film records the infoframe
  (hdrmeta.py) and the doctor shows the last one; if a KWin update starts
  passing metadata on, it warns, and passthrough with the TV's Dynamic Tone
  Mapping *Off* becomes worth testing.
- HDR FILMMAKER had Dynamic Tone Mapping *on* before this (not LG's
  default), so HDR films were tone-mapped twice. The desktop's Expert mode
  still has it on; lg-tv-play only sets HDR FILMMAKER.
- The C4's EDID advertises BT.709 primaries, which KWin passes to mpv as
  the HDR target gamut; mpv squeezed HDR films into BT.709 (its gamut
  warning on the test card starts at the 709 marks). mpv.conf sets
  `target-gamut=bt.2020`, so the TV maps colours to its ~P3 panel itself:
  ramps then saturate visibly further (13 Dec 2026).
- A saturated fire ramp (orange→red, 30–2,000 nits) compared with the TV's
  own player (static tone mapping from the file's metadata): mpv's
  `gamut-mapping-mode=perceptual` (its default, and its best mode here) thins
  pure red into orange from ~200 nits, while the TV holds red to ~500 nits.
  mpv models an ideal 980-nit BT.2020 display, so pure P3 red can only
  reach ~300 nits there. 15 Dec 2026.
- mpv uses HDR10+ scene peaks when a file has them; it ignores Dolby Vision
  L1 data with these settings.
- A/B with the test card: 203-nit UI and BT.2020 colours look the same on
  1,000- and 4,000-nit masters; the 4,000-nit ladder tracks to ~800-1,000
  nits, then rolls off with smaller but distinct steps.

## Known issues

- **HDMI No Signal after a long screen-off.** Reproduced 13 Dec 2026: after
  KDE turned the screen off (`kscreen-doctor --dpms off`) for 7 minutes, waking
  brought the picture back for ~19 s, then the TV lost the signal and the HDMI
  audio sink while KWin still listed the output as connected. Only replugging
  HDMI recovered it. Blanks of 5 s and 25 s woke cleanly. KDE's default
  "turn off screen" (about 10 min idle on AC, assumed, not checked) set this
  up during normal idle (12:53 that day); the October incidents looked the
  same. lg-tv-play won't start playback without a measured picture, and the
  doctor reports it, but neither prevents it. Untested ideas: turning the
  TV's panel off over webOS instead of DPMS, or a software recovery (DPMS
  cycle, input switch, mode change).
- **Hidden switches can't be read back.** Game Optimizer, ALLM, VRR and 4:4:4
  writes are acknowledged but not readable; see the table above for the last
  visual check. Re-check with `scripts/movie-state.py` and the remote after a
  firmware update or if picture behaviour seems wrong.
- **Vulkan Video decoding** deadlocks mpv at shutdown about one run in
  fifteen, with NVIDIA drivers 615 and 620 (main thread waiting in
  `mp_destroy`; it ignores SIGTERM). Playback uses `hwdec=nvdec`. When Vulkan
  ran, it reached the first frame 0.12 s sooner and played a UHD encode with
  seeking without drops. To re-test after a driver update, loop
  `scripts/live-check.py` with `hwdec=vulkan`; lg-tv-play stops an mpv that
  hasn't exited 5 s after playback ends.
- **Dolby Vision** plays as HDR10-equivalent PQ: mpv applies the RPU
  (including profile 5's reshaping) and the TV gets HDR10, not a DV signal.
  Profile 7 discs play their HDR10 base layer plus RPU, without the enhancement layer.
