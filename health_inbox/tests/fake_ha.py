"""A small fake Home Assistant for development and tests.

It speaks the parts of the WebSocket and REST APIs that Health Inbox uses:
authentication, `subscribe_events`, `get_states`, `get_config`, the device
and entity registry lists, `ping`, reading and clearing recorder statistics,
and `POST /api/services/...`.

Run it as a development target (it replays the scenarios in
`fixtures/scenarios` for the cuff and the scale in a loop, with fresh
timestamps and invented values). Its registry also holds a thermometer and a
plug, which the app lists as unsupported:

    python3 -m tests.fake_ha --port 8123

Then start the app with `HA_URL=http://localhost:8123 HA_TOKEN=fake-token`.

The registry, states and scenarios are written by hand from the source of
hass-omron and the core Xiaomi BLE integration. They are not captures from
real devices, and every value in them is invented.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import random
import sys
from datetime import datetime, timezone

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ws  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
DEFAULT_TOKEN = "fake-token"


def load_fixture(name: str):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        return json.load(fh)


def _now_iso(moment: datetime | None = None) -> str:
    return (moment or datetime.now(timezone.utc)).isoformat()


class FakeHA:
    def __init__(self, registry: dict | None = None, states: list[dict] | None = None, token: str = DEFAULT_TOKEN) -> None:
        registry = copy.deepcopy(registry if registry is not None else load_fixture("registry.json"))
        self.token = token
        self.config: dict = registry.get("config", {})
        self.devices: list[dict] = registry.get("devices", [])
        self.entities: list[dict] = registry.get("entities", [])
        self.states: dict[str, dict] = {}
        self.service_calls: list[dict] = []
        # Long-term statistics by statistic id, which for a sensor is its
        # entity id. Filled below for every sensor with a numeric state.
        self.statistics: dict[str, list[dict]] = {}
        # The id lists of every clear-statistics command received.
        self.statistics_cleared: list[list[str]] = []
        # Commands to answer with an error, to test failure handling.
        self.fail_commands: set[str] = set()
        self.connections = 0
        self._clients: dict[ws.WebSocket, dict[int, str]] = {}
        self._server: asyncio.Server | None = None
        self.port = 0
        for state in copy.deepcopy(states if states is not None else load_fixture("states.json")):
            stamp = _now_iso()
            state.setdefault("attributes", {})
            state.setdefault("last_changed", stamp)
            state.setdefault("last_updated", state["last_changed"])
            state.setdefault("last_reported", state["last_updated"])
            self.states[state["entity_id"]] = state
            try:
                mean = float(state["state"])
            except ValueError:
                continue
            if state["entity_id"].startswith("sensor.") and state["attributes"].get("unit_of_measurement"):
                self.statistics[state["entity_id"]] = [{"start": 1767225600000, "mean": mean, "min": mean, "max": mean}]

    # --- lifecycle --------------------------------------------------------

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self._server = await ws.serve(self._on_ws, host, port, http_handler=self._on_http)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        await self.drop_clients()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def drop_clients(self) -> None:
        """Close every WebSocket connection, as a Home Assistant restart would."""
        for client in list(self._clients):
            await client.close()
        self._clients.clear()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    # --- state machine ----------------------------------------------------

    async def set_state(self, entity_id: str, state, attributes: dict | None = None, *, at: datetime | None = None) -> bool:
        """Write a state the way Home Assistant does.

        Returns True when a state_changed event was fired. Writing the same
        state and attributes again fires nothing, exactly like the real
        thing: only last_reported moves.
        """
        stamp = _now_iso(at)
        old = self.states.get(entity_id)
        text = str(state)
        if attributes is None:
            attributes = dict(old["attributes"]) if old else {}
        if old is not None and old["state"] == text and old["attributes"] == attributes:
            old["last_reported"] = stamp
            return False
        new = {
            "entity_id": entity_id,
            "state": text,
            "attributes": attributes,
            "last_changed": stamp if old is None or old["state"] != text else old["last_changed"],
            "last_updated": stamp,
            "last_reported": stamp,
            "context": {"id": f"fake-{random.getrandbits(48):012x}", "parent_id": None, "user_id": None},
        }
        self.states[entity_id] = new
        await self._fire("state_changed", {"entity_id": entity_id, "old_state": old, "new_state": new}, stamp)
        return True

    async def fire_event(self, event_type: str, data: dict) -> None:
        await self._fire(event_type, data, _now_iso())

    async def _fire(self, event_type: str, data: dict, stamp: str) -> None:
        for client, subscriptions in list(self._clients.items()):
            for subscription_id, wanted in subscriptions.items():
                if wanted != event_type:
                    continue
                message = {
                    "id": subscription_id,
                    "type": "event",
                    "event": {"event_type": event_type, "data": data, "origin": "LOCAL", "time_fired": stamp},
                }
                try:
                    await client.send(json.dumps(message))
                except ws.WebSocketError:
                    self._clients.pop(client, None)

    async def play(self, scenario: list[dict], *, speed: float = 1.0, rng: random.Random | None = None) -> None:
        """Replay a scenario: a list of {"after": seconds, "changes": [...]} steps.

        A state of "$now" becomes the current time (to the second, like the
        cuff's clock). {"$rand": [low, high, decimals]} becomes an invented
        number in that range.
        """
        rng = rng or random.Random()
        for step in scenario:
            delay = float(step.get("after", 0)) / speed
            if delay > 0:
                await asyncio.sleep(delay)
            for change in step["changes"]:
                state = change["state"]
                if state == "$now":
                    state = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
                elif isinstance(state, dict) and "$rand" in state:
                    low, high, decimals = state["$rand"]
                    number = round(rng.uniform(low, high), decimals)
                    state = int(number) if decimals == 0 else number
                await self.set_state(change["entity_id"], state, change.get("attributes"))

    # --- WebSocket API ----------------------------------------------------

    async def _on_ws(self, client: ws.WebSocket) -> None:
        await client.send(json.dumps({"type": "auth_required", "ha_version": self.config.get("version")}))
        try:
            auth = json.loads(await client.recv())
            if auth.get("type") != "auth" or auth.get("access_token") != self.token:
                await client.send(json.dumps({"type": "auth_invalid", "message": "Invalid access token"}))
                return
            await client.send(json.dumps({"type": "auth_ok", "ha_version": self.config.get("version")}))
            self.connections += 1
            self._clients[client] = {}
            while True:
                message = json.loads(await client.recv())
                await client.send(json.dumps(self._answer(client, message)))
        except ws.WebSocketError:
            pass
        finally:
            self._clients.pop(client, None)

    def _answer(self, client: ws.WebSocket, message: dict) -> dict:
        message_id = message.get("id")
        command = message.get("type")
        result = None
        if command == "ping":
            return {"id": message_id, "type": "pong"}
        if command in self.fail_commands:
            return {
                "id": message_id,
                "type": "result",
                "success": False,
                "error": {"code": "timeout", "message": f"{command.split('/')[-1]} timed out"},
            }
        if command == "subscribe_events":
            self._clients[client][message_id] = message.get("event_type")
        elif command == "get_states":
            result = list(self.states.values())
        elif command == "get_config":
            result = self.config
        elif command == "config/device_registry/list":
            result = self.devices
        elif command == "config/entity_registry/list":
            result = self.entities
        elif command == "recorder/statistics_during_period":
            result = {
                statistic_id: self.statistics[statistic_id]
                for statistic_id in message.get("statistic_ids", [])
                if statistic_id in self.statistics
            }
        elif command == "recorder/clear_statistics":
            self.statistics_cleared.append(list(message.get("statistic_ids", [])))
            for statistic_id in message.get("statistic_ids", []):
                self.statistics.pop(statistic_id, None)
        elif command == "call_service":
            self.service_calls.append(
                {"domain": message.get("domain"), "service": message.get("service"), "data": message.get("service_data")}
            )
        else:
            return {
                "id": message_id,
                "type": "result",
                "success": False,
                "error": {"code": "unknown_command", "message": "Unknown command."},
            }
        return {"id": message_id, "type": "result", "success": True, "result": result}

    # --- REST API ---------------------------------------------------------

    async def _on_http(self, method: str, path: str, headers: dict[str, str], body: bytes) -> tuple[int, str, bytes]:
        def reply(status: int, payload) -> tuple[int, str, bytes]:
            return status, "application/json", json.dumps(payload).encode("utf-8")

        if headers.get("authorization") != f"Bearer {self.token}":
            return reply(401, {"message": "Unauthorized"})
        parts = path.split("?", 1)[0].strip("/").split("/")
        if parts[:1] == ["core"]:
            # Reached the way an app reaches Home Assistant through the
            # Supervisor proxy: http://supervisor/core/api/...
            parts = parts[1:]
        if method == "GET" and parts == ["api", "config"]:
            return reply(200, self.config)
        if method == "GET" and parts == ["api", "states"]:
            return reply(200, list(self.states.values()))
        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "services"]:
            try:
                data = json.loads(body or b"{}")
            except ValueError:
                return reply(400, {"message": "Invalid JSON"})
            self.service_calls.append({"domain": parts[2], "service": parts[3], "data": data})
            return reply(200, [])
        return reply(404, {"message": "Not found"})


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Fake Home Assistant for Health Inbox development")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8123)
    parser.add_argument("--token", default=DEFAULT_TOKEN)
    parser.add_argument("--interval", type=float, default=20.0, help="seconds between scenarios")
    parser.add_argument("--once", action="store_true", help="play each scenario once, then keep serving")
    args = parser.parse_args()

    fake = FakeHA(token=args.token)
    await fake.start(args.host, args.port)
    print(f"Fake Home Assistant on http://{args.host}:{fake.port} (token: {args.token})", flush=True)
    names = sorted(name for name in os.listdir(os.path.join(FIXTURES, "scenarios")) if name.endswith(".json"))
    while True:
        for name in names:
            await asyncio.sleep(args.interval)
            print(f"Playing {name}", flush=True)
            await fake.play(load_fixture(os.path.join("scenarios", name)))
        if args.once:
            print("All scenarios played; still serving.", flush=True)
            await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
