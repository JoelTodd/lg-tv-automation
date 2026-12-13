"""Workstation configuration: one TOML file plus XDG locations.

``~/.config/lg-tv-automation/config.toml`` (or ``$LG_TV_CONFIG``) holds the TV
address and, optionally, overrides for every profile value. Unknown keys are
rejected so a typo cannot silently fall back to a default.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

APP = "lg-tv-automation"


def _xdg(variable: str, fallback: str) -> Path:
    value = os.environ.get(variable, "").strip()
    return Path(value).expanduser() if value else Path.home() / fallback


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / APP


def config_path() -> Path:
    override = os.environ.get("LG_TV_CONFIG", "").strip()
    return Path(override).expanduser() if override else config_dir() / "config.toml"


def client_key_path() -> Path:
    return config_dir() / "client-key"


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    path = Path(base) if base else Path("/tmp") / f"{APP}-{os.getuid()}"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def state_dir() -> Path:
    path = _xdg("XDG_STATE_HOME", ".local/state") / APP
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


@dataclass(frozen=True)
class TvProfile:
    """Everything the TV is told for one viewing mode."""

    label: str
    icon: str
    picture_mode: str
    tru_motion: str | None
    game_features: bool  # Game Optimizer, ALLM, VRR and 4:4:4 bypass together
    tone_mapping: str | None = None  # HDR Dynamic Tone Mapping (on/off/HGIG) of the picture mode; None leaves it


@dataclass(frozen=True)
class TvSection:
    host: str = ""
    input: str = "HDMI_1"
    port: int = 3001
    tls: bool = True
    settle: float = 1.0  # Seconds to watch for the blackout after the game flags are written.


@dataclass(frozen=True)
class DisplaySection:
    output: str = "auto"  # KScreen output name, or "auto" for the connected LG TV.
    match_refresh: bool = True


@dataclass(frozen=True)
class MovieSection:
    label: str = "Blu-ray Player"
    icon: str = "bluray"
    sdr_picture_mode: str = "filmMaker"
    hdr_picture_mode: str = "hdrFilmMaker"
    tru_motion: str = "cinemaClear"
    # mpv tone-maps HDR to the peak KDE has for the TV (BT.2390, see mpv.conf); HGIG stops the TV mapping again.
    hdr_tone_mapping: str = "HGIG"


@dataclass(frozen=True)
class DesktopSection:
    label: str = "HDMI 1"
    icon: str = "HDMI_1"
    picture_mode: str = "expert1"
    hdr: bool = False


@dataclass(frozen=True)
class MpvSection:
    args: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    tv: TvSection = field(default_factory=TvSection)
    display: DisplaySection = field(default_factory=DisplaySection)
    movie: MovieSection = field(default_factory=MovieSection)
    desktop: DesktopSection = field(default_factory=DesktopSection)
    mpv: MpvSection = field(default_factory=MpvSection)

    @property
    def input_app(self) -> str:
        """webOS app id of the HDMI input, e.g. ``HDMI_1`` -> ``com.webos.app.hdmi1``."""
        return f"com.webos.app.{self.tv.input.lower().replace('_', '')}"

    def movie_profile(self, *, hdr: bool) -> TvProfile:
        m = self.movie
        return TvProfile(m.label, m.icon, m.hdr_picture_mode if hdr else m.sdr_picture_mode,
                         m.tru_motion, game_features=False, tone_mapping=m.hdr_tone_mapping if hdr else None)

    def desktop_profile(self) -> TvProfile:
        d = self.desktop
        return TvProfile(d.label, d.icon, d.picture_mode, None, game_features=True)


def _section(cls, data: object, name: str):
    if not isinstance(data, dict):
        raise ValueError(f"[{name}] must be a table")
    known = {f.name: f for f in fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"unknown key(s) in [{name}]: {', '.join(sorted(unknown))}")
    values = {}
    for key, value in data.items():
        default = getattr(cls(), key)
        if isinstance(default, tuple):
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{name}.{key} must be a list of strings")
            value = tuple(value)
        elif isinstance(default, bool) or isinstance(default, str):
            if type(value) is not type(default):
                raise ValueError(f"{name}.{key} must be a {type(default).__name__}")
        elif isinstance(default, (int, float)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name}.{key} must be a number")
        values[key] = value
    return cls(**values)


def parse_config(text: str) -> Config:
    data = tomllib.loads(text)
    sections = {f.name: f.type for f in fields(Config)}
    unknown = set(data) - set(sections)
    if unknown:
        raise ValueError(f"unknown section(s): {', '.join(sorted(unknown))}")
    classes = {"tv": TvSection, "display": DisplaySection, "movie": MovieSection,
               "desktop": DesktopSection, "mpv": MpvSection}
    return Config(**{name: _section(cls, data.get(name, {}), name) for name, cls in classes.items()})


def load_config() -> Config:
    path = config_path()
    try:
        config = parse_config(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RuntimeError(
            f"No configuration at {path}. Create it with at least:\n\n"
            '[tv]\nhost = "192.0.2.10"   # the TV\'s IP address\n'
        ) from None
    except (OSError, ValueError) as err:  # tomllib.TOMLDecodeError is a ValueError
        raise RuntimeError(f"Invalid configuration {path}: {err}") from err
    if not config.tv.host:
        raise RuntimeError(f"{path}: [tv] host is required.")
    return config
