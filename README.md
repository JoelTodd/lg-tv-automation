# lg-tv-play

Play a local movie on the LG OLED with the right display and TV settings, then
put the desktop back exactly as it was.

```bash
lg-tv-play ~/Videos/Some.Film.2160p.mkv
lg-tv-play ~/Videos/Some.Film/                  # a directory: its largest video
lg-tv-play film.mkv -- --start=1:02:00 --sid=2  # options after -- go to mpv
lg-tv-play --doctor                             # read-only health check
lg-tv-play --restore                            # back to the desktop profile
```

Built for one workstation: Fedora KDE Plasma (Wayland), an NVIDIA GPU, and an
LG webOS TV as the only display. See [docs/workstation.md](docs/workstation.md).

## What a run does

1. **Probe** the file with ffprobe: size, frame rate and dynamic range (SDR,
   HDR10, HLG or Dolby Vision). Unreadable files fail before anything changes.
2. **Display** (one atomic `kscreen-doctor` call): HDR and wide colour gamut
   on for HDR content, VRR off. For 25/50 fps content the refresh rate drops
   from 119.88 Hz to 100 Hz so every frame is shown for the same time; other
   rates already fit 119.88 Hz.
3. **TV** (webOS API): input classified as *Blu-ray Player* (keeps Low Latency
   off), Game Optimizer/ALLM/VRR/4:4:4 off, *FILMMAKER MODE* or *HDR FILMMAKER
   MODE*, TruMotion *Cinematic Movement*, and for HDR, Dynamic Tone Mapping
   *HGIG* (mpv does the tone mapping; see below). Everything readable is verified, and
   playback doesn't start unless the input and picture mode check out and the
   TV's own screenshot shows a picture.
4. **Play** with mpv in fullscreen, using [this project's mpv options](src/lg_tv_automation/mpv.conf)
   on top of `~/.config/mpv/mpv.conf`. Meanwhile a guard watches the TV: if
   the picture drops out, playback pauses until it's back, and picture
   settings the TV changes by itself are put back. Changes you make with the
   remote are kept.
5. **Restore** the original display mode with HDR off, and the TV's desktop
   profile (*HDMI 1*, Expert picture mode, game features on).

HDR is tone-mapped once, by mpv: a static BT.2390 curve per film, from its
metadata to the peak set for the TV in KDE's HDR calibration (System Settings →
Display & Monitor). Everything below the curve's knee keeps the grade exactly
(203-nit paper white and midtones, and everything on 1,000-nit masters at a
~1,000-nit peak); only brighter highlights roll off. The TV in HGIG shows what
it is sent without mapping again. KWin never passes a film's HDR metadata on to
the TV, so the TV couldn't tone-map per film itself. Colours go out untouched
(BT.2020) and the TV maps them to its panel; the TV's EDID claims only BT.709.

In a terminal, a dashboard shows progress, playback position, video format,
measured refresh rate and a live audio spectrum. mpv's keys work as usual.
Afterwards a report with timings and any warnings stays in the scrollback.
Without a terminal (or with `TERM=dumb`), plain log lines are printed instead.

Ctrl-C, SIGTERM or closing the terminal stops playback and restores the desktop; restoration itself
can't be interrupted. If the process is killed outright, the next run or
`lg-tv-play --restore` puts back the original display mode, which is saved in
`$XDG_RUNTIME_DIR`. Only one session can control the TV at a time.

## Setup

Needs `mpv`, `ffprobe` (ffmpeg-free), `kscreen-doctor` and Python 3.11+.
Optional: `pactl`/`parec` (pulseaudio-utils) for the audio spectrum.

```bash
scripts/setup.sh           # venv + ~/.local/bin/lg-tv-play; re-run after Python upgrades
```

Then create `~/.config/lg-tv-automation/config.toml`:

```toml
[tv]
host = "192.168.1.134"
```

The first connection shows a pairing prompt on the TV; the key is saved in
`~/.config/lg-tv-automation/client-key`. Every other setting has a default:
picture modes, labels, refresh matching, the KScreen output (found by its LG
EDID unless set), extra mpv arguments. See `Config` in
[config.py](src/lg_tv_automation/config.py) for the full list.

Run `lg-tv-play --doctor` after setup and after system updates. It checks
tools, config, the display output, the EDID override, the TV's connection and
state, the HDR metadata KWin sent during the last HDR film, and leftover sessions, and prints a fix for anything wrong. It doesn't
change anything.

## More

- [docs/architecture.md](docs/architecture.md): how it works and why each TV step exists
- [docs/development.md](docs/development.md): tests, the hardware simulator, live checks
- [docs/workstation.md](docs/workstation.md): this machine's baseline, EDID override, known issues
- [.claude/skills/lg-tv-control](.claude/skills/lg-tv-control/SKILL.md): agent-driven TV menu navigation via screenshots

MIT licensed. Never commit the TV address, pairing key or TV screenshots.
