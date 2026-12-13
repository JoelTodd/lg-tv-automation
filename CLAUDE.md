# lg-tv-play

Fedora KDE + NVIDIA → LG webOS TV movie playback. Read README.md, then
docs/architecture.md for the design and docs/development.md for test loops.

## Loops

- `.venv/bin/pytest`: the whole suite in ~3 s, parallel and hardware-free (simulated TV/KScreen/mpv). Run after every change.
- `.venv/bin/ruff check .`
- `.venv/bin/python scripts/simulate.py MOVIE`: the real CLI and dashboard against simulated hardware.
- `lg-tv-play --doctor`: read-only live check, safe at any time.
- `scripts/live-check.py`, `scripts/trace.py`, `scripts/movie-state.py`: **change the real TV and display; ask first.** The user is often watching that screen.

## Conventions

- The TV step sequence in tv.py was measured on the real TV; its docstring and docs/architecture.md say why each step exists. Don't reorder or drop steps without a live check and a menu check.
- New TV behaviour gets a FakeTV switch plus a test; new display behaviour gets a fake kscreen-doctor test.
- Keep docs to what is true now; git holds the history.
- Boot arguments, firmware and EDID changes only on explicit request.
