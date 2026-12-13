# Development

Feedback loops, from fastest to most real. Use the fastest one that can show
the change.

| Loop | Command | Time | Touches hardware |
| --- | --- | --- | --- |
| Test suite | `.venv/bin/pytest` | ~3 s | no |
| Simulator | `.venv/bin/python scripts/simulate.py MOVIE` | seconds | no |
| Doctor | `lg-tv-play --doctor` | <0.5 s | reads only |
| Live check | `.venv/bin/python scripts/live-check.py` | ~12 s per clip | **yes**: switches the TV and display |
| Trace | `.venv/bin/python scripts/trace.py MOVIE` | one playback | **yes** |
| Menu check | `scripts/movie-state.py sdr\|sdr25\|hdr`, then the remote | ~1 min | **yes** |
| Test card still | `python3 scripts/testcard.py hdr --size 1920x1080 --still 10.6 -o f.png` | <0.5 s | no |

Lint with `.venv/bin/ruff check .` (configured in `pyproject.toml`).

## Test suite

`pytest` runs in parallel (`-n auto --dist load` via pytest-xdist). conftest.py
starts the slowest tests first, so `load`'s round-robin spreads them across
workers and wall time stays near worker start-up plus the longest test (~3.3 s);
without that it drifted between 3.3 and 4.6 s with the order. Every test gets its own
sandbox: temporary XDG directories, a config pointing at a fresh simulated TV,
and fake tools first on `PATH`. Nothing reads or writes the real config, TV or
display. Useful variations:

```bash
.venv/bin/pytest -k session                # just the lifecycle scenarios
.venv/bin/pytest -m "not e2e" -n0          # skip real mpv; serial, for pdb/prints
.venv/bin/pytest --durations=10            # find slow tests
```

What's real and what's simulated:

- **ffprobe**: real, against tiny generated clips (SDR 24/25 fps, PQ HDR10,
  audio with cover art) cached in `.pytest_cache/d/clips-v1/`.
- **TV**: [`tests/fakes/tv.py`](../tests/fakes/tv.py), a websocket server
  speaking real SSAP: pairing, input status, picture/motion settings, the
  alert/Luna mechanism, the pointer socket and screenshots. It records every
  request and has switches for the failure modes seen on the real TV:
  `ignore_picture_paths`, `drift_to`, `fail_uris`, `silent_uris`, signal loss.
  Like the real C4, it remembers a picture mode per 4:4:4 Pass Through state,
  pushes setting changes to subscribers but never input status, and serves
  real JPEG screenshots (black while there is no picture). With
  `renegotiation=(delay, duration)` it blacks out at once when Game Optimizer
  changes, drops the signal flag after `delay`, and undoes picture writes
  made during the drop; `on_drop` can make the fake KScreen forget settings
  at that moment. `picture=False` is a signal without a picture. For guard
  tests, `hiccup()` and `change()` act mid-film; `on_subscribe` says when the
  guard has started watching, so they can be timed from that instead of the
  clock.
  `ThreadedTV` runs it in a thread for subprocess tests.
- **KScreen**: [`tests/fakes/bin/kscreen-doctor`](../tests/fakes/bin/kscreen-doctor)
  reads and writes a JSON state file and logs each call.
- **mpv**: [`tests/fakes/mpv-bin/mpv`](../tests/fakes/mpv-bin/mpv) serves JSON
  IPC and exits like mpv, with configurable duration, exit status,
  SIGTERM-ignoring and a shutdown hang; it answers pause get/set and can log
  them (`FAKE_MPV_COMMANDS`). The `e2e` tests use **real mpv** with null outputs.
- **Terminal**: `run_in_terminal` in `test_cli.py` runs the command on a
  pseudo-terminal, so the dashboard, alternate screen, PTY relay and report
  are covered.

Tests shorten the TV verify/signal/retry timeouts and the guard's intervals through `monkeypatch` in
`conftest.py`. The real values only matter on real hardware.

To add a scenario, use `conftest.play()` for an in-process session, or
`lg_tv_play()` / `run_in_terminal()` for the real command, and assert on the
`FakeTV` fields and `sandbox.output` / `sandbox.kscreen_changes()`.

### What the 94 tests cover

Each one guards a behaviour that broke or was measured on this machine; a test
that only re-checks Python or a library doesn't belong here.

| File | Tests | Covers |
| --- | --- | --- |
| test_session.py | 20 | Whole sessions against the simulated TV, KScreen and mpv: SDR/HDR/25 fps setup and exact restore, stops at every stage, mpv crashes/hangs/SIGTERM-ignoring, recovery after a killed run, lost display settings after the HDMI hotplug, the playback guard (drop + repair, remote changes kept), HDR infoframe recording |
| test_tv.py | 18 | The TV sequence and client: pairing, errors/timeouts, flag order, renegotiation waits, picture-mode write fallbacks, drift repair, picture measurement, connect retries |
| test_units.py | 38 | Pure logic: config validation, media classification (incl. DV profile 5), frame-rate/cadence choice, KScreen state, EDID/connector finding, logging on a closed terminal, test card self-test, infoframe parsing; most are table rows of one test each |
| test_cli.py | 10 | The real command as a subprocess: argument parsing, SIGTERM/SIGHUP, the doctor, the remote, real mpv headless, the dashboard in a real PTY |
| test_dashboard.py | 8 | Rendering at the smallest and a typical terminal size, notices, the exit report, wide characters, the spectrum |

Removed in the Dec 2026 review: a frozen-dataclass check (tests Python), a
separate EDID-vendor test (folded into connector finding), a client
subscription test (the guard session tests exercise subscriptions end to end),
and redundant cadence and terminal-size rows.

## Simulator

`scripts/simulate.py MOVIE [--seconds N] [--real-mpv] [-- mpv options]` runs
the real `lg-tv-play`, dashboard included, against the simulated TV and
KScreen. Afterwards it prints the KScreen calls made and the TV's final state.
Use it to work on the dashboard or the session flow without touching the TV.
With `--real-mpv` the movie really plays, on the current display settings.

## Live check

Ask before running it: it changes what's on the TV. It plays the 4K test card
(SDR 23.976, SDR 25 → 100 Hz, HDR10) for 4 s each, muted, through the real
command, prints time-to-first-frame and total time per clip, then runs
`--doctor`. Clips are cached in `~/.cache/lg-tv-automation/testcard/`. Run single
clips with e.g. `scripts/live-check.py hdr`, or the HLG one with `hlg`.

## Test card (scripts/testcard.py)

A 12-second 2D animation drawn with cairo and Pango, so it runs on the system
`python3` (Fedora's python3-cairo and python3-gobject), not the venv. Pixel, a
very wide-gamut teal robot, works through a checklist and points at each chart
in turn, then flattens a bug. Every colour is specified in nits in a named
gamut and encoded for the format before drawing, and `zscale` only converts
RGB to YCbCr, so the code values are exact: decoded HDR10 patches land within
half a 10-bit code of their PQ targets. The charts:

- **How bright**: a nits ladder to the master's peak. HDR10 is a 1,000-nit P3
  master like most films (`--peak 4000|10000` for others), with matching
  metadata and nothing brighter. mpv can measure each frame's peak (99.995th
  percentile) by default; on the first version of this card, content above
  the TV's peak made that dynamic mapping compress the whole picture.
  lg-tv-play now uses a static BT.2390 map instead (see the README), and
  `--peak 4000` against the default card is the A/B test for it.
- **How dark**: true black plus near-black steps (0.005–1 nit, or 8-bit codes
  17–32 for SDR).
- **How spicy**: ramps from white to the native primaries, with marks where
  BT.709 and P3 end.
- **Staircases**: full-range, shadow and hue ramps.
- **Frame strip**, **clap-o-meter** (a flash on the first frame of every
  second, with a click at that exact sample), and **pixel peeping** (1-pixel
  patterns in output pixels).
- The ticker moves a whole number of output pixels per frame. Arrows and
  corner brackets touch the edges for overscan. The speakers go left, then right.

Clips take ~14 s each at 4K (4 parallel render/encode segments, joined
without re-encoding). `--still` renders one frame to a PNG, with HDR
tone-mapped for viewing; `--self-test` (run by pytest) checks the colour
maths against published values and draws a small frame of each format.

Expected on this workstation (Dec 2026): first frame 4.7–4.8 s, about 13 s
in total for a 4 s clip. About 3.2 s of the first frame is the TV's HDMI
renegotiation, ~0.35 s the screenshot confirming the picture, and 0.65 s
mpv's start (half of that is NVIDIA Vulkan device creation).

## Trace

`scripts/trace.py` runs the real command (any `lg-tv-play` arguments) with
every SSAP request, Luna write, KScreen call and TV step timestamped on
stderr. For a single question, such as "does this flag drop the signal?",
write a short scratch script against `WebOSClient`/`TvController`; the
experiments behind the TV sequence were done that way.

## Menu check

Hidden settings can't be read back, so their effect is checked in the TV's
own menus. `scripts/movie-state.py sdr|sdr25|hdr` puts the display and TV
into that movie state without playing anything. Inspect with the remote (see
the [skill](../.claude/skills/lg-tv-control/SKILL.md)), then run
`lg-tv-play --restore`.

## Dependencies

`constraints-tested.txt` pins the versions the suite last passed with;
`scripts/setup.sh` installs with it. To update: `pip install -U -e '.[dev]'`,
run the suite and a live check, then `pip freeze --exclude-editable >
constraints-tested.txt` (keep the header comment).
