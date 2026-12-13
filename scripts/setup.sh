#!/usr/bin/env bash
# Create or refresh the virtual environment and link lg-tv-play into ~/.local/bin.
# Safe to re-run, e.g. after a Fedora upgrade changes the system Python.
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
BIN="${XDG_BIN_HOME:-$HOME/.local/bin}"

python3 -m venv --upgrade-deps "$ROOT/.venv" >/dev/null
"$ROOT/.venv/bin/pip" install -q -c "$ROOT/constraints-tested.txt" -e "$ROOT[dev]"

mkdir -p "$BIN"
if [[ -e "$BIN/lg-tv-play" && ! -L "$BIN/lg-tv-play" ]]; then
    printf 'Not replacing non-symlink %s\n' "$BIN/lg-tv-play" >&2
    exit 1
fi
ln -sfn "$ROOT/bin/lg-tv-play" "$BIN/lg-tv-play"
printf 'Installed: %s -> %s\n' "$BIN/lg-tv-play" "$ROOT/bin/lg-tv-play"
[[ ":$PATH:" == *":$BIN:"* ]] || printf 'Note: %s is not on PATH.\n' "$BIN" >&2
