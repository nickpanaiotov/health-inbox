"""Minimal RFC 6455 WebSocket client and server on asyncio streams.

The standard library has no WebSocket implementation and the project keeps
third-party dependencies to zero, so this module implements the small part of
the protocol the Home Assistant API needs: text messages, fragmentation,
ping/pong and close. No extensions, no compression.

The server half exists for the fake Home Assistant used in development and
tests. It also answers plain HTTP requests on the same port so the fake can
serve the few REST endpoints the app calls.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import ssl
import struct
from typing import Awaitable, Callable
from urllib.parse import urlsplit

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

# Home Assistant answers get_states and the registry lists in one message,
# which runs to a few megabytes on a large install.
MAX_MESSAGE_SIZE = 64 * 1024 * 1024
MAX_HEADER_SIZE = 64 * 1024


class WebSocketError(Exception):
    """Handshake or protocol failure."""


class ConnectionClosed(WebSocketError):
    """The peer closed the connection, cleanly or not."""


def _accept_key(key: str) -> str:
    digest = hashlib.sha1((key + _GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _mask(data: bytes, key: bytes) -> bytes:
    if not data:
        return data
    # XOR against the repeated key as one big integer: far faster than a
    # per-byte loop on multi-megabyte payloads.
    repeated = key * (len(data) // 4) + key[: len(data) % 4]
    return (
        int.from_bytes(data, "big") ^ int.from_bytes(repeated, "big")
    ).to_bytes(len(data), "big")


async def _read_http_head(reader: asyncio.StreamReader) -> tuple[str, dict[str, str]]:
    """Read a request or status line plus headers. Header names are lowercased."""
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as err:
        raise ConnectionClosed("connection closed during HTTP handshake") from err
    except asyncio.LimitOverrunError as err:
        raise WebSocketError("HTTP header too large") from err
    if len(raw) > MAX_HEADER_SIZE:
        raise WebSocketError("HTTP header too large")
    lines = raw.decode("latin-1").split("\r\n")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return lines[0], headers


class WebSocket:
    """One open connection. Use `connect()` or `serve()` to get one."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        is_client: bool,
        path: str = "/",
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._is_client = is_client
        self._closed = False
        self._send_lock = asyncio.Lock()
        self.path = path

    @property
    def closed(self) -> bool:
        return self._closed

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise ConnectionClosed("connection is closed")
        head = bytearray([0x80 | opcode])
        mask_bit = 0x80 if self._is_client else 0
        length = len(payload)
        if length < 126:
            head.append(mask_bit | length)
        elif length < 1 << 16:
            head.append(mask_bit | 126)
            head += struct.pack("!H", length)
        else:
            head.append(mask_bit | 127)
            head += struct.pack("!Q", length)
        if self._is_client:
            key = os.urandom(4)
            head += key
            payload = _mask(payload, key)
        async with self._send_lock:
            try:
                self._writer.write(bytes(head) + payload)
                await self._writer.drain()
            except (ConnectionError, OSError) as err:
                self._drop()
                raise ConnectionClosed(str(err) or "connection lost") from err

    async def _read_frame(self) -> tuple[bool, int, bytes]:
        try:
            b0, b1 = await self._reader.readexactly(2)
            length = b1 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", await self._reader.readexactly(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", await self._reader.readexactly(8))
            if length > MAX_MESSAGE_SIZE:
                raise WebSocketError("frame too large")
            key = await self._reader.readexactly(4) if b1 & 0x80 else None
            payload = await self._reader.readexactly(length)
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as err:
            self._drop()
            raise ConnectionClosed("connection lost") from err
        if b0 & 0x70:
            raise WebSocketError("reserved bits set; extensions are not supported")
        if key is not None:
            payload = _mask(payload, key)
        return bool(b0 & 0x80), b0 & 0x0F, payload

    async def send(self, text: str) -> None:
        await self._send_frame(OP_TEXT, text.encode("utf-8"))

    async def recv(self) -> str:
        """Return the next text message. Raises ConnectionClosed at the end.

        Not safe to cancel mid-message: run it from a single reader task.
        """
        parts: list[bytes] = []
        size = 0
        while True:
            fin, opcode, payload = await self._read_frame()
            if opcode == OP_PING:
                await self._send_frame(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                try:
                    await self._send_frame(OP_CLOSE, payload[:2])
                except ConnectionClosed:
                    pass
                await self._shutdown()
                raise ConnectionClosed("closed by peer")
            if opcode not in (OP_TEXT, OP_BINARY, OP_CONT):
                raise WebSocketError(f"unexpected opcode {opcode:#x}")
            size += len(payload)
            if size > MAX_MESSAGE_SIZE:
                raise WebSocketError("message too large")
            parts.append(payload)
            if fin:
                return b"".join(parts).decode("utf-8")

    async def close(self) -> None:
        if not self._closed:
            try:
                await self._send_frame(OP_CLOSE, struct.pack("!H", 1000))
            except WebSocketError:
                pass
        await self._shutdown()

    def _drop(self) -> None:
        """The connection is gone: release the socket without a close frame."""
        self._closed = True
        self._writer.close()

    async def _shutdown(self) -> None:
        self._closed = True
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except (ConnectionError, OSError, ssl.SSLError):
            pass


async def connect(url: str, *, timeout: float = 15.0) -> WebSocket:
    """Open a client connection to a ws:// or wss:// URL."""
    parts = urlsplit(url)
    if parts.scheme not in ("ws", "wss") or not parts.hostname:
        raise WebSocketError("WebSocket URL must start with ws:// or wss://")
    secure = parts.scheme == "wss"
    port = parts.port or (443 if secure else 80)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    host_header = parts.hostname if parts.port is None else f"{parts.hostname}:{port}"

    async def _open() -> WebSocket:
        reader, writer = await asyncio.open_connection(
            parts.hostname,
            port,
            ssl=ssl.create_default_context() if secure else None,
        )
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            writer.write(
                (
                    f"GET {target} HTTP/1.1\r\n"
                    f"Host: {host_header}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n"
                    "\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            status_line, headers = await _read_http_head(reader)
            status = status_line.split(" ", 2)
            if len(status) < 2 or status[1] != "101":
                raise WebSocketError(f"server refused the upgrade: {status_line.strip()}")
            if headers.get("sec-websocket-accept") != _accept_key(key):
                raise WebSocketError("bad Sec-WebSocket-Accept from server")
        except BaseException:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError, ssl.SSLError):
                pass
            raise
        return WebSocket(reader, writer, is_client=True, path=target)

    try:
        return await asyncio.wait_for(_open(), timeout)
    except asyncio.TimeoutError as err:
        raise WebSocketError("timed out connecting") from err
    except (ConnectionError, OSError) as err:
        raise WebSocketError(f"cannot connect: {err}") from err


WsHandler = Callable[[WebSocket], Awaitable[None]]
# (method, path, headers, body) -> (status, content_type, body)
HttpHandler = Callable[[str, str, dict[str, str], bytes], Awaitable[tuple[int, str, bytes]]]


async def serve(
    ws_handler: WsHandler,
    host: str,
    port: int,
    *,
    http_handler: HttpHandler | None = None,
) -> asyncio.Server:
    """Start a server that upgrades WebSocket requests and passes them to
    `ws_handler`. Other HTTP requests go to `http_handler` if given."""

    async def on_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line, headers = await _read_http_head(reader)
            method, _, rest = request_line.partition(" ")
            path = rest.split(" ", 1)[0] or "/"
            if headers.get("upgrade", "").lower() == "websocket":
                key = headers.get("sec-websocket-key", "")
                writer.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {_accept_key(key)}\r\n"
                        "\r\n"
                    ).encode("ascii")
                )
                await writer.drain()
                ws = WebSocket(reader, writer, is_client=False, path=path)
                try:
                    await ws_handler(ws)
                finally:
                    await ws.close()
                return
            body = b""
            length = int(headers.get("content-length") or 0)
            if 0 < length <= MAX_MESSAGE_SIZE:
                body = await reader.readexactly(length)
            if http_handler is None:
                status, ctype, payload = 404, "text/plain", b"not found"
            else:
                status, ctype, payload = await http_handler(method, path, headers, body)
            writer.write(
                (
                    f"HTTP/1.1 {status} X\r\n"
                    f"Content-Type: {ctype}\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    "Connection: close\r\n"
                    "\r\n"
                ).encode("ascii")
                + payload
            )
            await writer.drain()
        except (WebSocketError, ConnectionError, OSError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            # Wait for the close to finish: a stream left half closed is
            # reported as an unclosed resource when it is collected.
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionError, OSError, ssl.SSLError):
                pass

    return await asyncio.start_server(on_connection, host, port)
