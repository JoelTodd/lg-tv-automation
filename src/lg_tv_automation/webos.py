"""A minimal LG webOS (SSAP) client: pairing, requests, subscriptions, Luna
calls, buttons and screenshots.

Only what playback and the maintenance transport use. Replies are matched by
message id, every round trip has a deadline, and a dropped connection fails
all pending requests (and ends all subscriptions) immediately instead of
leaving them to time out.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import ssl
import time
import urllib.parse
import urllib.request
from collections.abc import AsyncIterator
from importlib import resources
from pathlib import Path
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidURI, WebSocketException

from .log import log

MANIFEST = json.loads(resources.files(__package__).joinpath("webos_manifest.json").read_text())
REQUEST_TIMEOUT = 5.0
PAIRING_TIMEOUT = 60.0
CONNECT_RETRY_DELAY = 0.5
OPEN_TIMEOUT = 2.0  # Per attempt; a healthy open takes 0.05-0.1 s, a stuck one never finishes.
MAX_IMAGE_BYTES = 16 * 1024 * 1024
IMAGE_TYPES = {b"\xff\xd8\xff": ".jpg", b"\x89PNG\r\n\x1a\n": ".png"}


class WebOSError(RuntimeError):
    pass


def _tls_context() -> ssl.SSLContext:
    # The TV presents a self-signed certificate for its LAN address.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def read_client_key(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def download_image(uri: str, host: str) -> bytes:
    """Fetch a TV screenshot: only from the TV itself, never via redirects, bounded in size and time."""
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme not in {"http", "https"} or parsed.hostname != host or parsed.username or parsed.password:
        raise WebOSError("Screenshot URL is not hosted by the TV.")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args):
            raise WebOSError("Unexpected screenshot redirect.")

    opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=_tls_context()))
    deadline, chunks, total = time.monotonic() + 5, [], 0
    with opener.open(uri, timeout=3) as response:
        while chunk := response.read1(65536):
            total += len(chunk)
            if total > MAX_IMAGE_BYTES or time.monotonic() > deadline:
                raise WebOSError("TV screenshot is too large or too slow.")
            chunks.append(chunk)
    data = b"".join(chunks)
    if not any(data.startswith(magic) for magic in IMAGE_TYPES):
        raise WebOSError("TV screenshot is not a JPEG or PNG image.")
    return data


def write_client_key(path: Path, key: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(key + "\n")


def _body(uri: str, reply: dict) -> dict[str, Any]:
    body = reply.get("payload")
    body = body if isinstance(body, dict) else {}
    if reply.get("type") == "error" or body.get("returnValue") is False:
        detail = body.get("errorText") or reply.get("error") or body
        raise WebOSError(f"{uri} failed: {detail}")
    return body


class WebOSClient:
    def __init__(self, host: str, key_path: Path, *, port: int = 3001, tls: bool = True):
        self.host = host
        self.key_path = key_path
        self.url = f"{'wss' if tls else 'ws'}://{host}:{port}"
        self._tls = _tls_context() if tls else None
        self._ws: ClientConnection | None = None
        self._pointer: ClientConnection | None = None
        self._reader: asyncio.Task | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._subscriptions: dict[str, asyncio.Queue] = {}
        self._ids = itertools.count(1)

    @property
    def connected(self) -> bool:
        return self._reader is not None and not self._reader.done()

    async def connect(self, *, timeout: float = 8.0, attempts: int = 3) -> None:
        """Open the socket and register, waiting longer if the TV shows a pairing prompt.

        The TV occasionally refuses a connection or never answers (seen after
        playback, after menu actions and once at idle: an 8 s hang), so each
        attempt gets OPEN_TIMEOUT and opening is retried.
        """
        await self.close()
        for attempt in range(attempts):
            try:
                self._ws = await asyncio.wait_for(self._open(self.url), min(timeout, OPEN_TIMEOUT))
                break
            except (OSError, TimeoutError, WebSocketException, InvalidURI) as err:
                if attempt == attempts - 1 or isinstance(err, InvalidURI):
                    raise WebOSError(f"Cannot reach the TV at {self.url}: "
                                     f"{type(err).__name__}{f': {err}' if str(err) else ''}") from err
                await asyncio.sleep(CONNECT_RETRY_DELAY * (attempt + 1))
        try:
            await self._register(timeout)
        except BaseException:
            await self.close()
            raise
        self._reader = asyncio.create_task(self._read_loop(self._ws))

    async def _open(self, url: str) -> ClientConnection:
        return await connect(url, ssl=self._tls if url.startswith("wss:") else None,
                             ping_interval=None, max_size=None, close_timeout=2)

    async def _register(self, timeout: float) -> None:
        assert self._ws is not None
        key = read_client_key(self.key_path)
        payload = {"forcePairing": False, "pairingType": "PROMPT", "manifest": MANIFEST}
        if key:
            payload["client-key"] = key
        await self._ws.send(json.dumps({"type": "register", "id": "register_0", "payload": payload}))
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            try:
                message = json.loads(await asyncio.wait_for(self._ws.recv(), max(0, remaining)))
            except TimeoutError:
                raise WebOSError("TV did not complete pairing in time. Accept the prompt on the TV and retry.") from None
            except ConnectionClosed as err:
                raise WebOSError(f"TV closed the connection during pairing: {err}") from err
            if not isinstance(message, dict) or message.get("id") != "register_0":
                continue
            kind, body = message.get("type"), message.get("payload") or {}
            if kind == "registered":
                new_key = body.get("client-key")
                if new_key and new_key != key:
                    write_client_key(self.key_path, new_key)
                return
            if kind == "response" and body.get("pairingType") == "PROMPT":
                log("Accept the pairing prompt on the TV.")
                deadline = asyncio.get_running_loop().time() + PAIRING_TIMEOUT
                continue
            raise WebOSError(f"TV refused registration: {message.get('error') or body}")

    async def _read_loop(self, ws: ClientConnection) -> None:
        try:
            async for raw in ws:
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                queue = self._subscriptions.get(message.get("id"))
                if queue is not None:
                    queue.put_nowait(message)
                    continue
                future = self._pending.pop(message.get("id"), None)
                if future is not None and not future.done():
                    future.set_result(message)
        except ConnectionClosed:
            pass
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(WebOSError("TV connection closed."))
            self._pending.clear()
            for queue in self._subscriptions.values():
                queue.put_nowait(None)

    async def request(self, uri: str, payload: dict | None = None, *, timeout: float = REQUEST_TIMEOUT) -> dict[str, Any]:
        """One SSAP round trip. Raises WebOSError on error replies, timeouts and disconnects."""
        if not self.connected or self._ws is None:
            raise WebOSError("Not connected to the TV.")
        message_id = f"req_{next(self._ids)}"
        future = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        try:
            await self._ws.send(json.dumps({"id": message_id, "type": "request",
                                            "uri": f"ssap://{uri}", "payload": payload or {}}))
            reply = await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise WebOSError(f"No reply from the TV to {uri} within {timeout:g}s.") from None
        except ConnectionClosed as err:
            raise WebOSError("TV connection closed.") from err
        finally:
            self._pending.pop(message_id, None)
        return _body(uri, reply)

    async def subscribe(self, uri: str, payload: dict | None = None) -> AsyncIterator[dict[str, Any]]:
        """Yield the current value, then each change the TV pushes. Ends when the connection closes."""
        if not self.connected or self._ws is None:
            raise WebOSError("Not connected to the TV.")
        message_id = f"sub_{next(self._ids)}"
        queue: asyncio.Queue = asyncio.Queue()
        self._subscriptions[message_id] = queue
        try:
            await self._ws.send(json.dumps({"id": message_id, "type": "subscribe",
                                            "uri": f"ssap://{uri}", "payload": {**(payload or {}), "subscribe": True}}))
            first = True
            while True:
                if first:
                    try:
                        message = await asyncio.wait_for(queue.get(), REQUEST_TIMEOUT)
                    except TimeoutError:
                        raise WebOSError(f"No reply from the TV to {uri} within {REQUEST_TIMEOUT:g}s.") from None
                    first = False
                else:
                    message = await queue.get()
                if message is None:
                    return
                yield _body(uri, message)
        except ConnectionClosed:
            return
        finally:
            self._subscriptions.pop(message_id, None)

    async def screenshot(self) -> bytes:
        """The TV's own capture of what it is showing (JPEG)."""
        shot = await self.request("tv/executeOneShot")
        return await asyncio.to_thread(download_image, str(shot.get("imageUri")), self.host)

    async def luna(self, uri: str, params: dict, *, timeout: float = 3.0) -> None:
        """Run an internal Luna call via the notification-alert callback.

        webOS does not expose some settings (HDMI/Game Optimizer flags,
        per-input picture modes) over SSAP. An alert whose button, close and
        failure handlers all invoke the Luna URI is created and immediately
        closed; closing runs the handler. The call's own result is not
        observable, so callers must verify effects separately where possible.
        """
        target = {"uri": f"luna://{uri}", "params": params}
        alert = await self.request("system.notifications/createAlert", {
            "message": "Applying...",
            "buttons": [{"label": "", "onClick": target["uri"], "params": params}],
            "onclose": target, "onfail": target,
        }, timeout=timeout)
        alert_id = alert.get("alertId")
        if not alert_id:
            raise WebOSError(f"createAlert returned no alertId for {uri}; the setting was not applied.")
        await self.request("system.notifications/closeAlert", {"alertId": alert_id}, timeout=timeout)

    async def button(self, name: str) -> None:
        """Send one remote-control key over the pointer-input socket."""
        if self._pointer is None:
            socket = await self.request("com.webos.service.networkinput/getPointerInputSocket")
            path = socket.get("socketPath")
            if not isinstance(path, str):
                raise WebOSError("TV returned no pointer-input socket.")
            try:
                self._pointer = await asyncio.wait_for(self._open(path), REQUEST_TIMEOUT)
            except (OSError, TimeoutError, WebSocketException) as err:
                raise WebOSError(f"Cannot open the TV's input socket: {err}") from err
        try:
            await self._pointer.send(f"type:button\nname:{name}\n\n")
        except ConnectionClosed as err:
            self._pointer = None
            raise WebOSError("TV input socket closed.") from err

    async def current_app(self) -> str:
        return str((await self.request("com.webos.applicationManager/getForegroundAppInfo")).get("appId", ""))

    async def launch(self, app_id: str) -> None:
        await self.request("system.launcher/launch", {"id": app_id})

    async def close(self) -> None:
        sockets, self._ws, self._pointer = (self._pointer, self._ws), None, None
        for ws in sockets:
            if ws is not None:
                try:
                    await asyncio.wait_for(ws.close(), 3)
                except (OSError, TimeoutError, WebSocketException):
                    pass
        if self._reader is not None:
            reader, self._reader = self._reader, None
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
