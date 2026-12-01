import asyncio
import struct
import unittest

from app import ws


class WebSocketTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, handler, http_handler=None):
        server = await ws.serve(handler, "127.0.0.1", 0, http_handler=http_handler)
        self.addAsyncCleanup(self._stop, server)
        return server.sockets[0].getsockname()[1]

    @staticmethod
    async def _stop(server):
        server.close()
        await server.wait_closed()

    async def test_echo_small_and_large_messages(self):
        async def echo(socket):
            try:
                while True:
                    await socket.send(await socket.recv())
            except ws.ConnectionClosed:
                pass

        port = await self.start(echo)
        client = await ws.connect(f"ws://127.0.0.1:{port}/api/websocket")
        # 7-bit, 16-bit and 64-bit length encodings, plus non-ASCII text.
        for text in ("hi", "é°Ω" * 50, "x" * 70_000, "y" * 3_000_000):
            await client.send(text)
            self.assertEqual(await asyncio.wait_for(client.recv(), 10), text)
        await client.close()
        self.assertTrue(client.closed)

    async def test_fragments_and_pings_from_the_server(self):
        async def handler(socket):
            await socket._send_frame(ws.OP_PING, b"are-you-there")
            # A text message split in three frames with a ping in between.
            socket._writer.write(bytes([0x00 | ws.OP_TEXT, 3]) + b"abc")
            await socket._send_frame(ws.OP_PING, b"")
            socket._writer.write(bytes([0x00 | ws.OP_CONT, 3]) + b"def")
            socket._writer.write(bytes([0x80 | ws.OP_CONT, 3]) + b"ghi")
            await socket._writer.drain()
            # The client's pongs arrive as control frames while we wait.
            with self.assertRaises(ws.ConnectionClosed):
                await socket.recv()

        port = await self.start(handler)
        client = await ws.connect(f"ws://127.0.0.1:{port}/")
        self.assertEqual(await asyncio.wait_for(client.recv(), 5), "abcdefghi")
        await client.close()

    async def test_peer_close_raises_connection_closed(self):
        async def handler(socket):
            await socket.send("bye")

        port = await self.start(handler)
        client = await ws.connect(f"ws://127.0.0.1:{port}/")
        self.assertEqual(await client.recv(), "bye")
        with self.assertRaises(ws.ConnectionClosed):
            await asyncio.wait_for(client.recv(), 5)
        with self.assertRaises(ws.ConnectionClosed):
            await client.send("too late")

    async def test_abrupt_disconnect_raises_connection_closed(self):
        async def handler(socket):
            socket._writer.transport.abort()

        port = await self.start(handler)
        client = await ws.connect(f"ws://127.0.0.1:{port}/")
        with self.assertRaises(ws.ConnectionClosed):
            await asyncio.wait_for(client.recv(), 5)
        # The lost connection released its socket without being asked to.
        self.assertTrue(client.closed)
        self.assertTrue(client._writer.transport.is_closing())

    async def test_plain_http_on_the_same_port(self):
        async def http(method, path, headers, body):
            return 200, "text/plain", f"{method} {path} {body.decode()}".encode()

        async def never(socket):
            raise AssertionError("not a websocket request")

        port = await self.start(never, http)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"POST /api/x HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\nhi")
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        await writer.wait_closed()
        self.assertTrue(reply.startswith(b"HTTP/1.1 200"))
        self.assertTrue(reply.endswith(b"POST /api/x hi"))

    async def test_refused_upgrade_and_bad_urls(self):
        async def http(method, path, headers, body):
            return 404, "text/plain", b"nope"

        async def no_upgrade(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(no_upgrade, "127.0.0.1", 0)
        self.addAsyncCleanup(self._stop, server)
        port = server.sockets[0].getsockname()[1]
        with self.assertRaisesRegex(ws.WebSocketError, "refused the upgrade"):
            await ws.connect(f"ws://127.0.0.1:{port}/")
        with self.assertRaises(ws.WebSocketError):
            await ws.connect("http://127.0.0.1/")
        # Nothing listens on a port we just closed.
        closed = await asyncio.start_server(no_upgrade, "127.0.0.1", 0)
        closed_port = closed.sockets[0].getsockname()[1]
        closed.close()
        await closed.wait_closed()
        with self.assertRaisesRegex(ws.WebSocketError, "cannot connect"):
            await ws.connect(f"ws://127.0.0.1:{closed_port}/")

    def test_masking_round_trip(self):
        key = b"\x01\x02\x03\x04"
        for size in (0, 1, 3, 4, 5, 1000):
            data = bytes(range(256)) * (size // 256) + bytes(range(size % 256))
            self.assertEqual(ws._mask(ws._mask(data, key), key), data)
        self.assertEqual(ws._mask(b"\x00\x00\x00\x00\x00", key), b"\x01\x02\x03\x04\x01")
        self.assertEqual(struct.unpack("!H", struct.pack("!H", 1000))[0], 1000)


if __name__ == "__main__":
    unittest.main()
