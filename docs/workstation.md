# Workstation baseline

Current as of 13 December 2026. `lg-tv-play --doctor` checks the parts marked ✔︎.

| | |
| --- | --- |
| OS | Fedora 44 KDE, Plasma/KWin 6.8.4 (Wayland), kernel 7.3 |
| GPU | NVIDIA RTX 4070 Ti, driver 620.85 (open modules). KWin and mpv render on it |
| iGPU | AMD Radeon 610M (Ryzen 7 9800X3D), enabled in firmware since 2 Dec 2026, no display attached |
| TV ✔︎ | LG OLED55C45LA (C4, 2024), webOS 24, firmware 23.30 (Dec 2026); webOS input `HDMI_1` |
| Output ✔︎ | KScreen `HDMI-A-3` (was `HDMI-A-1` before the iGPU appeared), found by EDID |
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

The kernel argument names the connector:
`drm.edid_firmware=HDMI-A-3:edid/lg-tv-sscr2-no-allm-vrr.bin`. When the iGPU
was enabled, the TV's connector was renumbered and the old `HDMI-A-1`
argument silently stopped applying. The doctor compares the live EDID
(`/sys/class/drm/card*-HDMI-A-3/edid`) with the firmware file and prints the
`grubby` command to fix a mismatch. If the iGPU is disabled again, the
connector goes back to `HDMI-A-1` and the doctor will say so.

With the override active, KScreen reports no VRR policy. Without it, it
reports `vrrPolicy` (set to *never*), and lg-tv-play sets VRR to *never* for
movies either way.

## Known issues

- **HDMI No Signal after transitions.** Twice (Oct 2026) the TV lost the
  signal while KScreen still showed the output as connected; unplugging and
  replugging HDMI recovered it. The cause is unknown and one incident happened
  without any writes. lg-tv-play checks `hdmiSignalExist` and won't start
  playback without a signal.
- **Picture mode drift.** Once, the restored desktop showed `filmMaker`
  although the API had verified `expert1`. Profiles now re-check and repair
  the mode once after the hidden HDMI writes; it hasn't recurred.
- **Hidden switches can't be read back.** Game Optimizer, ALLM, VRR and 4:4:4
  writes are acknowledged but not readable. They were visually confirmed (Oct
  2026) for the desktop, SDR movie and HDR movie profiles. Re-check with the
  remote if picture behaviour seems wrong.
- **Vulkan Video decoding** stalled mpv at shutdown with driver 615, so
  playback uses `hwdec=nvdec`. That may be fixed in 620; to test, play with
  `-- --hwdec=vulkan` a few times and see whether it exits promptly.
- **Dolby Vision** plays as HDR10-equivalent PQ: mpv applies the RPU
  (including profile 5's reshaping) and the TV gets HDR10, not a DV signal.
