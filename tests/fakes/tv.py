"""A simulated LG TV speaking real SSAP over a local websocket.

It models only what lg-tv-play relies on (input, classification, picture mode,
per-mode TruMotion, hidden "other" settings via the alert/Luna trick, the
pointer socket and screenshots), records every request, and has switches to
reproduce the failure modes seen on the real TV. Like the real C4, it keeps a
picture mode per 4:4:4 Pass Through state and loads it when that flag changes.
With ``renegotiation`` set, changing the Game Optimizer master switch drops the
HDMI signal after a delay, and the signal's return undoes picture writes made
while it was down.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.http11 import Response

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 60
CLIENT_KEY = "fake-client-key"


@dataclass
class FakeTV:
    app: str = "com.webos.app.hdmi1"
    label: str = "HDMI 1"
    icon: str = "HDMI_1"
    signal: bool = True
    picture_mode: str = "expert1"
    motion: dict[str, str] = field(default_factory=lambda: {"expert1": "off", "filmMaker": "off", "hdrFilmMaker": "off"})
    other: dict[str, Any] = field(default_factory=dict)
    # Fault injection
    ignore_picture_paths: set[str] = field(default_factory=set)  # "current-app", "system", "per-input"
    drift_to: str | None = None    # Picture mode to drift to after the next hidden-setting write.
    fail_uris: set[str] = field(default_factory=set)
    silent_uris: set[str] = field(default_factory=set)  # Never answered.
    signal_after_launch: bool = True
    renegotiation: tuple[float, float] | None = None  # (delay, duration) of the HDMI drop after a flag change.
    memory: dict[str, str] = field(default_factory=dict)  # 4:4:4 Pass Through ("on"/"off") -> picture mode.
    on_drop: Any = None  # Called when the signal drops (e.g. to make the fake KWin forget the output's settings).
    # Records
    requests: list[tuple[str, dict]] = field(default_factory=list)
    luna_calls: list[dict] = field(default_factory=list)
    buttons: list[str] = field(default_factory=list)
    connections: int = 0
    port: int = 0
    _alerts: dict[str, dict] = field(default_factory=dict)
    _server: Any = None

    # --- Server ---------------------------------------------------------------

    async def start(self, port: int = 0) -> FakeTV:
        self._server = await serve(self._handle, "127.0.0.1", port, process_request=self._http)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    async def __aenter__(self) -> FakeTV:
        return await self.start()

    async def __aexit__(self, *_exc) -> None:
        await self.stop()

    def _http(self, _connection, request):
        if request.path == "/shot.jpg":
            return Response(HTTPStatus.OK, "OK", Headers({"Content-Type": "image/jpeg"}), JPEG)
        return None

    async def _handle(self, ws: ServerConnection) -> None:
        if ws.request.path == "/pointer":
            async for message in ws:
                fields = dict(line.split(":", 1) for line in str(message).splitlines() if ":" in line)
                if fields.get("type") == "button":
                    self.buttons.append(fields["name"])
            return
        self.connections += 1
        async for raw in ws:
            message = json.loads(raw)
            if message.get("type") == "register":
                key = message["payload"].get("client-key")
                if key != CLIENT_KEY:
                    await ws.send(json.dumps({"type": "response", "id": message["id"],
                                              "payload": {"pairingType": "PROMPT", "returnValue": True}}))
                await ws.send(json.dumps({"type": "registered", "id": message["id"],
                                          "payload": {"client-key": CLIENT_KEY}}))
                continue
            uri = message["uri"].removeprefix("ssap://")
            payload = message.get("payload") or {}
            self.requests.append((uri, payload))
            if uri in self.silent_uris:
                continue
            if uri in self.fail_uris:
                await ws.send(json.dumps({"type": "error", "id": message["id"], "error": "500 Application error",
                                          "payload": {"returnValue": False, "errorText": "injected failure"}}))
                continue
            try:
                body = self._respond(uri, payload)
                reply = {"type": "response", "id": message["id"], "payload": {"returnValue": True, **body}}
            except KeyError as err:
                reply = {"type": "error", "id": message["id"], "error": f"404 no such service or method {err}"}
            await ws.send(json.dumps(reply))

    # --- Behaviour ------------------------------------------------------------

    @property
    def input_status(self) -> dict:
        return {"id": "HDMI_1", "label": self.label, "icon": f"{self.icon}.png",
                "connected": True, "hdmiSignalExist": self.signal}

    def _respond(self, uri: str, payload: dict) -> dict:
        match uri:
            case "com.webos.applicationManager/getForegroundAppInfo":
                return {"appId": self.app}
            case "system.launcher/launch":
                self.app = payload["id"]
                self.signal = self.signal or self.signal_after_launch
                return {}
            case "com.webos.service.eim/getAllInputStatus":
                return {"devices": [self.input_status]}
            case "com.webos.service.eim/setDeviceInfo":
                self.label, self.icon = payload["label"], payload["icon"].removesuffix(".png")
                return {}
            case "settings/getSystemSettings":
                (key,) = payload["keys"]
                values = {"pictureMode": self.picture_mode, "truMotionMode": self.motion.get(self.picture_mode, "off")}
                if key not in values:
                    raise KeyError(key)
                return {"settings": {key: values[key]}}
            case "settings/setSystemSettings":
                if "system" not in self.ignore_picture_paths:
                    self._set_picture(payload["settings"]["pictureMode"])
                return {}
            case "system.notifications/createAlert":
                alert_id = f"alert-{len(self._alerts) + 1}"
                self._alerts[alert_id] = payload
                return {"alertId": alert_id}
            case "system.notifications/closeAlert":
                alert = self._alerts.pop(payload["alertId"])
                self._luna(alert["onclose"]["uri"], alert["onclose"]["params"])
                return {}
            case "com.webos.service.networkinput/getPointerInputSocket":
                return {"socketPath": f"ws://127.0.0.1:{self.port}/pointer"}
            case "com.webos.service.update/getCurrentSWInformation":
                return {"product_name": "webOSTV 24", "minor_ver": "23.30.00"}
            case "tv/executeOneShot":
                return {"imageUri": f"http://127.0.0.1:{self.port}/shot.jpg"}
        raise KeyError(uri)

    def _luna(self, uri: str, params: dict) -> None:
        assert uri == "luna://com.webos.settingsservice/setSystemSettings", uri
        self.luna_calls.append(params)
        category, settings = params["category"], params["settings"]
        if category == "other":
            optimizer, pass_through = self.other.get("gameOptimization"), self._pass_through()
            self.other.update(settings)
            if self.drift_to is not None:
                self.picture_mode, self.drift_to = self.drift_to, None
            if self._pass_through() != pass_through:
                self.picture_mode = self.memory.get(self._pass_through(), self.picture_mode)
            if self.renegotiation is not None and self.other.get("gameOptimization") != optimizer:
                self._renegotiate()
            return
        path = "current-app" if category == "picture" else "per-input"
        if "pictureMode" in settings and path not in self.ignore_picture_paths:
            self._set_picture(settings["pictureMode"])
        if "truMotionMode" in settings:
            # "picture$hdmi1.<mode>.2d.x" targets one mode; plain "picture" the active one.
            mode = category.split(".")[1] if category.startswith("picture$") else self.picture_mode
            self.motion[mode] = settings["truMotionMode"]

    def _pass_through(self) -> str | None:
        return self.other.get("444BypassHDMI1")

    def _set_picture(self, mode: str) -> None:
        self.picture_mode = mode
        if self.signal and self._pass_through() is not None:
            self.memory[self._pass_through()] = mode

    def _renegotiate(self) -> None:
        delay, duration = self.renegotiation
        loop = asyncio.get_running_loop()

        def back() -> None:
            self.signal = True
            self.picture_mode = self.memory.get(self._pass_through(), self.picture_mode)

        def drop() -> None:
            self.signal = False
            if self.on_drop is not None:
                self.on_drop()

        loop.call_later(delay, drop)
        loop.call_later(delay + duration, back)

    # --- Assertions helpers ---------------------------------------------------

    def game_features(self) -> str | None:
        """'on'/'off' if every hidden HDMI flag agrees, else None."""
        values = {self.other.get(k) for k in ("gameOptimization", "gameOptimizationHDMI1", "enableALLM",
                                              "inputOptimization", "enableQuickGame", "444BypassHDMI1")}
        values.add((self.other.get("gameMode") or {}).get("hdmi1"))
        return values.pop() if len(values) == 1 else None

    def uris(self) -> list[str]:
        return [uri for uri, _ in self.requests]


class ThreadedTV:
    """Run a FakeTV on its own event loop, for tests that launch lg-tv-play as a subprocess."""

    def __init__(self, tv: FakeTV | None = None):
        self.tv = tv or FakeTV()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)

    def __enter__(self) -> FakeTV:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self.tv.start(), self._loop).result(5)
        return self.tv

    def __exit__(self, *_exc) -> None:
        asyncio.run_coroutine_threadsafe(self.tv.stop(), self._loop).result(5)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
