"""What HDR metadata KWin actually sends the TV: the connector's HDR_OUTPUT_METADATA, read through libdrm.

KWin (Plasma 6.8) always sends PQ with zero mastering and content light levels,
whatever the film carries, so the TV can't tone-map per film and mpv does it
instead (see mpv.conf). During HDR playback the session reads the infoframe
once and records it; the doctor reports the last reading, so a KWin update
that starts passing metadata on doesn't go unnoticed. Reading is best effort:
it needs no privileges (property reads only) but never fails playback.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import glob
import json
import os
import struct
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import state_dir
from .log import log

EOTFS = {0: "SDR", 1: "HDR (gamma)", 2: "PQ", 3: "HLG"}
CONNECTOR_TYPES = {11: "HDMI-A", 12: "HDMI-B", 10: "DP", 14: "eDP"}
OBJECT_CONNECTOR = 0xC0C0C0C0
OBSERVE_DELAY = 3.0  # KWin sets the infoframe once mpv's HDR surface is on screen.


@dataclass(frozen=True)
class HdrInfoframe:
    eotf: str
    max_mastering: int   # nits
    min_mastering: float  # nits
    max_cll: int
    max_fall: int

    @property
    def has_metadata(self) -> bool:
        return any((self.max_mastering, self.max_cll, self.max_fall))

    def describe(self) -> str:
        if not self.has_metadata:
            return f"{self.eotf}, no mastering or light-level metadata"
        return (f"{self.eotf}, mastering {self.max_mastering} nits, MaxCLL {self.max_cll}, "
                f"MaxFALL {self.max_fall}")


def parse(blob: bytes) -> HdrInfoframe:
    """struct hdr_output_metadata: u32 type, then the CTA-861 static metadata infoframe."""
    _type, eotf, _descriptor = struct.unpack_from("<IBB", blob, 0)
    max_mastering, min_mastering, max_cll, max_fall = struct.unpack_from("<4H", blob, 22)
    return HdrInfoframe(EOTFS.get(eotf, str(eotf)), max_mastering, min_mastering / 10000, max_cll, max_fall)


def read(connector: str) -> HdrInfoframe | None:
    """The infoframe on ``connector`` (e.g. HDMI-A-3); None if it has none (SDR) or isn't found."""
    drm = _libdrm()
    for card in sorted(glob.glob("/dev/dri/card*")):
        try:
            fd = os.open(card, os.O_RDONLY | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            blob = _connector_blob(drm, fd, connector)
        finally:
            os.close(fd)
        if blob is not None:
            return parse(blob) if blob else None
    return None


def record_path() -> Path:
    return state_dir() / "hdr-infoframe.json"


def record(info: HdrInfoframe, movie: Path) -> None:
    data = {**asdict(info), "movie": movie.name, "time": time.strftime("%Y-%m-%d %H:%M")}
    record_path().write_text(json.dumps(data) + "\n")


def last() -> tuple[HdrInfoframe, str] | None:
    """The last recorded infoframe and when it was seen, if any."""
    try:
        data = json.loads(record_path().read_text())
        seen = data.pop("time")
        data.pop("movie", None)
        return HdrInfoframe(**data), seen
    except (OSError, ValueError, KeyError, TypeError):
        return None


async def observe(connector: str, movie: Path) -> None:
    """Read the infoframe once HDR playback is on screen, record it, and say so if it carries metadata."""
    await asyncio.sleep(OBSERVE_DELAY)
    try:
        info = await asyncio.to_thread(read, connector)
    except Exception as err:  # Best effort: libdrm or the kernel may not cooperate.
        log(f"Couldn't read the HDR metadata sent to the TV ({err}).")
        return
    if info is None:
        log("The TV is getting no HDR infoframe during HDR playback.")
        return
    record(info, movie)
    if info.has_metadata:
        log(f"KWin now passes HDR metadata on to the TV ({info.describe()}): letting the TV tone-map "
            "per film may now be possible (see docs/workstation.md, HDR tone mapping).")


# --- libdrm ---------------------------------------------------------------------------

class _Resources(ctypes.Structure):
    _fields_ = [("count_fbs", ctypes.c_int), ("fbs", ctypes.POINTER(ctypes.c_uint32)),
                ("count_crtcs", ctypes.c_int), ("crtcs", ctypes.POINTER(ctypes.c_uint32)),
                ("count_connectors", ctypes.c_int), ("connectors", ctypes.POINTER(ctypes.c_uint32)),
                ("count_encoders", ctypes.c_int), ("encoders", ctypes.POINTER(ctypes.c_uint32)),
                ("min_width", ctypes.c_uint32), ("max_width", ctypes.c_uint32),
                ("min_height", ctypes.c_uint32), ("max_height", ctypes.c_uint32)]


class _Connector(ctypes.Structure):  # Leading fields of drmModeConnector only.
    _fields_ = [("connector_id", ctypes.c_uint32), ("encoder_id", ctypes.c_uint32),
                ("connector_type", ctypes.c_uint32), ("connector_type_id", ctypes.c_uint32)]


class _Properties(ctypes.Structure):
    _fields_ = [("count_props", ctypes.c_uint32), ("props", ctypes.POINTER(ctypes.c_uint32)),
                ("prop_values", ctypes.POINTER(ctypes.c_uint64))]


class _Property(ctypes.Structure):  # Leading fields of drmModePropertyRes only.
    _fields_ = [("prop_id", ctypes.c_uint32), ("flags", ctypes.c_uint32), ("name", ctypes.c_char * 32)]


class _Blob(ctypes.Structure):
    _fields_ = [("id", ctypes.c_uint32), ("length", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _libdrm() -> ctypes.CDLL:
    name = ctypes.util.find_library("drm")
    if name is None:
        raise OSError("libdrm not found")
    drm = ctypes.CDLL(name)
    for function, result in (("drmModeGetResources", _Resources), ("drmModeGetConnector", _Connector),
                             ("drmModeObjectGetProperties", _Properties), ("drmModeGetProperty", _Property),
                             ("drmModeGetPropertyBlob", _Blob)):
        getattr(drm, function).restype = ctypes.POINTER(result)
    return drm


def _connector_blob(drm: ctypes.CDLL, fd: int, connector: str) -> bytes | None:
    """HDR_OUTPUT_METADATA bytes of ``connector`` on this card: b"" if unset, None if not on this card."""
    resources = drm.drmModeGetResources(fd)
    if not resources:
        return None
    try:
        for i in range(resources.contents.count_connectors):
            connector_id = resources.contents.connectors[i]
            info = drm.drmModeGetConnector(fd, connector_id)
            if not info:
                continue
            kind, number = info.contents.connector_type, info.contents.connector_type_id
            drm.drmModeFreeConnector(info)
            if f"{CONNECTOR_TYPES.get(kind, kind)}-{number}" != connector:
                continue
            return _blob(drm, fd, connector_id)
        return None
    finally:
        drm.drmModeFreeResources(resources)


def _blob(drm: ctypes.CDLL, fd: int, connector_id: int) -> bytes:
    properties = drm.drmModeObjectGetProperties(fd, connector_id, OBJECT_CONNECTOR)
    if not properties:
        return b""
    try:
        for j in range(properties.contents.count_props):
            prop = drm.drmModeGetProperty(fd, properties.contents.props[j])
            name = prop.contents.name if prop else b""
            if prop:
                drm.drmModeFreeProperty(prop)
            if name != b"HDR_OUTPUT_METADATA":
                continue
            blob_id = properties.contents.prop_values[j]
            if not blob_id:
                return b""
            blob = drm.drmModeGetPropertyBlob(fd, blob_id)
            if not blob:
                return b""
            try:
                return ctypes.string_at(blob.contents.data, blob.contents.length)
            finally:
                drm.drmModeFreePropertyBlob(blob)
        return b""
    finally:
        drm.drmModeFreeObjectProperties(properties)
