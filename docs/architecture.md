# Architecture

```
cli.py          argument parsing, signal handling → session / doctor
session.py      the playback lifecycle, session lock, crash-recovery state
media.py        resolve the movie, ffprobe → MediaInfo (fps, SDR/HDR10/HLG/Dolby Vision)
display.py      KScreen: find the TV's output, plan movie/desktop states, apply atomically
tv.py           apply a TvProfile through webOS and verify it
webos.py        minimal SSAP websocket client: pairing, requests, Luna calls, buttons
player.py       run mpv, observe it over JSON IPC, relay its output, stop it
dashboard.py    session state, live dashboard loop, exit report
render.py       pure text rendering of dashboard frames
spectrum.py     read-only capture of mpv's own audio stream → 24-band spectrum
doctor.py       read-only health checks
remote.py       one remote-control action + screenshot, for agent-driven menu work
config.py       config.toml → frozen dataclasses; XDG paths
mpv.conf        playback options passed to mpv with --include
```

Dependencies: `websockets` (SSAP) and `numpy` (FFT). External tools: mpv,
ffprobe, kscreen-doctor, and optionally pactl/parec.

## Session lifecycle

`session.play_movie` runs **probe → connect → prepare display → prepare TV →
play → restore**, holding an exclusive `flock` in `$XDG_RUNTIME_DIR` for the
whole run. The `remote` tool takes the same lock.

- The probe runs first, so a bad file never triggers pairing or hardware changes.
- Connecting to the TV and reading KScreen happen concurrently.
- `Workstation` records what it has touched (`display_touched`, `tv_touched`)
  and `restore()` reverts exactly that. It never raises; it returns failures,
  and any failure makes the exit status nonzero.
- Before the first display change, the original `DisplayState` (mode, HDR,
  WCG, VRR) goes to `lg-tv-play.state.json`. It is removed after a clean
  restore. If a later run finds it, it restores that baseline rather than the
  (possibly movie-mode) current state. `--restore` does the same on demand.
- TV restoration opens a fresh connection first: hours of playback can leave
  a socket that looks open but is dead.

### Stopping

Signals never cancel tasks. SIGINT/SIGTERM set an `asyncio.Event`:

- During preparation, it is checked between steps. An in-flight TV or
  KScreen command always completes, so restoration never races a half-sent change.
- During playback, `player.play` terminates mpv (SIGKILL after 3 s) when it
  is set.
- Restoration doesn't check it at all; each step has its own deadline.
  Another Ctrl-C only prints "please wait".

mpv's own Ctrl-C/`q` handling also works: exit status 4 (quit by user) maps to
130, like an interrupted run.

## Display planning (display.py)

`Output.from_kscreen` parses `kscreen-doctor -j`. The TV's output is found
by reading `/sys/class/drm/card*-*/edid` for the LG manufacturer id `GSM`. DRM
connector names change with GPU enumeration, and enabling the iGPU renamed
`HDMI-A-1` to `HDMI-A-3`.

`movie_state` keeps the current mode unless the content's frame rate doesn't
fit it. A refresh rate *fits* when `refresh / (fps × n)` is within 1% of 1
for some whole `n`, which is the speed change mpv's `video-sync=display-resample`
absorbs. At 119.88 Hz, 23.976/24/29.97/30/59.94/60 fps fit and 25/50 don't.
It then picks the highest-refresh mode at the same resolution that fits
(100 Hz on this TV). `actions` turns a target into `kscreen-doctor`
arguments. Everything goes in one call (one link retrain), and VRR is only
touched when the output reports a policy.

## TV profile sequence (tv.py)

Each step is there because of behaviour observed on the real TV:

1. **Bring HDMI 1 to the front** if another app is showing.
2. **Classify the input** (label + icon). This decides LG's processing path. As
   a generic HDMI/PC input, Low Latency stayed on even with every hidden flag
   off; as *Blu-ray Player* it turns off. Failure is critical.
3. **Hidden HDMI flags** via the Luna alert trick (below), in a fixed order:
   the Game Optimizer master switch goes first when enabling and last when
   disabling, and 4:4:4 bypass always goes last. A settle delay follows (1 s by default).
4. **Picture mode**, if it differs. Three write paths are tried in turn, each
   verified by reading the mode back: Luna current-app, SSAP system settings,
   Luna per-input/dynamic-range category. Different firmware states honour
   different ones. If all fail, that's a warning here; step 7 decides.
5. **TruMotion** (movies only): current app, then per-mode category, verified.
6. If 4 or 5 wrote anything (or failed partway), **resend the hidden flags**,
   because picture writes can reset them.
7. **Final check**: the picture mode was seen to drift after step 6, so it is
   read once more. If wrong, it is repaired once (mode, motion, flags) and
   re-verified. A persistent mismatch is critical.
8. **HDMI signal**: KScreen can show a healthy output while the TV says *No
   Signal*. `hdmiSignalExist` must be true (or come back within 6 s). Critical.

Critical failures stop playback before mpv starts and trigger restoration.
Warnings are logged and playback continues.

### The Luna alert trick (webos.py)

Hidden settings (`category: other`) and per-input picture settings aren't
writable over SSAP. `WebOSClient.luna` creates a notification alert whose
button, `onclose` and `onfail` handlers all point at the Luna URI, then closes
it immediately. Closing runs the handler. The call's result isn't returned,
which is why the settings that can be read back are always verified.

## Playback (player.py)

mpv gets `--include=mpv.conf`, `--input-ipc-server=<private socket>`, then
`[mpv] args` from the config, then any arguments after `--` on the command line.
The JSON IPC observer feeds the dashboard and detects the first frame
(`playback-restart`, or `time-pos` advancing). With the dashboard on, mpv's
stdout/stderr go to a private PTY that we read. Its messages become
diagnostics instead of overwriting the screen, while its stdin stays the real
terminal so its keys work.

The spectrum finds mpv's own PipeWire/Pulse stream by PID (`pactl`). It
records only that stream from its sink's monitor (`parec --monitor-stream`),
computes 24 log-spaced bands, and saves nothing.

## Maintenance remote (remote.py)

Some TV state exists only in menus. `python -m lg_tv_automation.remote
observe|button KEY|launch APP|done` performs one action and saves a
screenshot to `~/.local/state/lg-tv-automation/screenshots/`. The calling
agent reads the image and decides what to do next; nothing is scripted. HOME
and EXIT are refused, and only Game Optimizer and HDMI apps can be launched.
See the [lg-tv-control skill](../.claude/skills/lg-tv-control/SKILL.md).
