"""Fixtures: a fake Nuki bridge, Nuki Web API and help center behind Home Assistant's HTTP session."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import timedelta
from hashlib import sha256
from unittest.mock import Mock

import aiohttp
import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from nacl.secret import SecretBox
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.nuki_ng import nuki
from custom_components.nuki_ng.constants import CONF_WEBHOOK_ID, DOMAIN

BRIDGE = "192.168.1.50"
TOKEN = "bridge-secret"
WEB_TOKEN = "web-secret"
HASS_URL = "http://192.168.1.10:8123"
HOOK_ID = "f" * 64
HARDWARE_ID = 123456789
LOCK_ID = 0x30E6840A
OPENER_ID = 0x1A2B3C4D
WEB_LOCK_ID = int(f"4{LOCK_ID:x}", 16)
WEB_OPENER_ID = int(f"2{OPENER_ID:x}", 16)

# Lock action code -> new state, per device kind
LOCK_EFFECT = {1: (3, "unlocked"), 2: (1, "locked"), 3: (5, "unlatched"), 4: (1, "locked"), 5: (5, "unlatched")}
OPENER_EFFECT = {1: (3, "rto active"), 2: (1, "online"), 3: (5, "open")}


def lock_item() -> dict:
    return {
        "deviceType": 4,
        "nukiId": LOCK_ID,
        "name": "Haustür",
        "firmwareVersion": "4.2.1",
        "lastKnownState": {
            "mode": 2,
            "state": 1,
            "stateName": "locked",
            "batteryCritical": False,
            "batteryCharging": False,
            "batteryChargeState": 80,
            "keypadBatteryCritical": False,
            "doorsensorState": 2,
            "doorsensorStateName": "door closed",
            "timestamp": "2026-12-07T10:00:00+00:00",
        },
    }


def opener_item() -> dict:
    return {
        "deviceType": 2,
        "nukiId": OPENER_ID,
        "name": "Eingang",
        "firmwareVersion": "1.8.1",
        "lastKnownState": {
            "mode": 2,
            "state": 1,
            "stateName": "online",
            "batteryCritical": False,
            "ringactionState": False,
            "ringactionTimestamp": "2026-12-07T09:00:00+00:00",
            "timestamp": "2026-12-07T10:00:00+00:00",
        },
    }


def web_items() -> list:
    return [
        {
            "smartlockId": WEB_LOCK_ID,
            "type": 4,
            "name": "Haustür",
            "firmwareVersion": 263425,
            "config": {"name": "Haustür", "buttonEnabled": True},
            "advancedConfig": {"autoLock": False, "lngTimeout": 20},
            "state": {"mode": 2, "state": 1, "batteryCritical": False, "batteryCharge": 80, "doorState": 2},
            "updateDate": "2026-12-07T10:00:00.000Z",
        },
        {
            "smartlockId": WEB_OPENER_ID,
            "type": 2,
            "name": "Eingang",
            "firmwareVersion": 67585,
            "config": {"name": "Eingang"},
            "openerAdvancedConfig": {"doorbellSuppression": 4, "soundLevel": 100},
            "state": {"mode": 2, "state": 1, "batteryCritical": False},
            "updateDate": "2026-12-07T10:00:00.000Z",
        },
        # Smart Door (type 3) is bridge only and must be skipped by the web list
        {"smartlockId": 99, "type": 3, "name": "Ignored"},
    ]


class Reply:
    """A canned answer: HTTP status with a JSON/text body."""

    def __init__(self, status=200, json=None, text=None):
        self.status, self.json, self.text = status, json, text


def connect_error() -> aiohttp.ClientConnectorError:
    key = Mock(host=BRIDGE, port=8080, ssl=False)
    return aiohttp.ClientConnectorError(key, OSError(113, "No route to host"))


class FakeNuki:
    """Everything Nuki on the network: bridge, web API, discovery and help center."""

    def __init__(self) -> None:
        self.auth_modes = {"encrypted", "hashed", "plain"}
        self.bridge_hosts: set[str] = set()
        self.calls: list[tuple[str, str, dict, object]] = []
        self.queued: dict[str, list] = defaultdict(list)
        self.devices = {LOCK_ID: lock_item(), OPENER_ID: opener_item()}
        self.boot = dt_util.utcnow().replace(microsecond=0) - timedelta(hours=1)
        self.info = {
            "bridgeType": 1,
            "ids": {"hardwareId": HARDWARE_ID, "serverId": 987654},
            "versions": {"firmwareVersion": "2.14.0", "wifiFirmwareVersion": "1.2.0"},
            "serverConnected": True,
            "scanResults": [
                {"nukiId": LOCK_ID, "type": 4, "name": "Haustür", "rssi": -60, "paired": True},
                {"nukiId": OPENER_ID, "type": 2, "name": "Eingang", "rssi": -70, "paired": True},
            ],
        }
        self.callbacks: list[dict] = []
        self._callback_id = 0
        self.log: list[dict] = []
        self.web = web_items()
        self.auths = {
            WEB_LOCK_ID: [
                {"id": "auth1", "name": "Kevin", "enabled": True, "type": 0, "remoteAllowed": True,
                 "lockCount": 5, "lastActiveDate": "2026-12-07T09:30:00.000Z"},
                {"id": "auth2", "name": "Code", "enabled": False, "type": 13},
            ],
            WEB_OPENER_ID: [],
        }
        self.web_logs = {
            WEB_LOCK_ID: [
                {"date": "2026-12-07T09:40:00.000Z", "name": "Auto", "action": 99, "deviceType": 4},
                {"date": "2026-12-07T09:30:00.000Z", "name": "Kevin", "action": 2, "deviceType": 4},
                {"date": "2026-12-07T09:00:00.000Z", "name": "Anna", "action": 3, "deviceType": 4},
                {"date": "2026-12-07T08:00:00.000Z", "name": "Old", "action": 1, "deviceType": 4},
            ],
            WEB_OPENER_ID: [
                "junk",
                {"date": "2026-12-07T09:10:00.000Z", "name": "Kevin", "action": 3, "deviceType": 2},
            ],
        }
        self.discovery = {"bridges": [{"bridgeId": 1, "ip": BRIDGE, "port": 8080}]}
        self.probe: dict[str, int | BaseException] = {}  # host -> status of the webhook HEAD probe
        self.articles = [
            {
                "title": "Release Notes: Nuki Smart Lock 4.3.0",
                "html_url": "https://help.nuki.io/hc/en-001/articles/1",
                "body": "<ul><li>Better battery</li></ul>",
                "created_at": "2026-11-01T00:00:00Z",
            }
        ]

    # ---- helpers for tests ---------------------------------------------

    def queue(self, path: str, *replies) -> None:
        """Answer the next requests to path with these replies.

        A reply is a Reply, an exception to raise, JSON, or a callable that gets
        the query and returns (or raises) one of those.
        """
        self.queued[path].extend(replies)

    def requests(self, path: str, method: str | None = None) -> list:
        return [c for c in self.calls if c[1] == path and (method is None or c[0] == method)]

    def set_state(self, dev_id: int, state: int, name: str, ts: str) -> None:
        last = self.devices[dev_id]["lastKnownState"]
        last.update(state=state, stateName=name, timestamp=ts)

    # ---- dispatch --------------------------------------------------------

    async def __call__(self, method, url, data):
        method = method.upper()
        path = url.path
        query = dict(url.query)
        self.calls.append((method, path, query, data))
        if self.queued.get(path):
            reply = self.queued[path].pop(0)
            if callable(reply) and not isinstance(reply, type):
                reply = reply(query)
            if isinstance(reply, BaseException):
                raise reply
            if not isinstance(reply, Reply):
                reply = Reply(json=reply)
            return self._response(method, url, reply)
        if path.startswith("/api/webhook/"):  # HEAD probe of the webhook
            status = self.probe.get(url.host, 200)
            if isinstance(status, BaseException):
                raise status
            reply = Reply(status=status)
        elif url.host == "api.nuki.io":
            reply = self._web(method, path, data)
        elif url.host == "help.nuki.io":
            reply = Reply(json={"results": self.articles, "next_page": None})
        else:
            self.bridge_hosts.add(url.host)
            reply = self._bridge(path, query)
        return self._response(method, url, reply)

    @staticmethod
    def _response(method, url, reply: Reply):
        return AiohttpClientMockResponse(method, url, status=reply.status, json=reply.json, text=reply.text)

    def _auth_ok(self, q: dict) -> bool:
        if "ctoken" in q:
            if "encrypted" not in self.auth_modes:
                return False
            box = SecretBox(sha256(TOKEN.encode()).digest())
            try:
                box.decrypt(bytes.fromhex(q["ctoken"]), bytes.fromhex(q["nonce"]))
            except Exception:  # noqa: BLE001
                return False
            return True
        if "hash" in q:
            expected = sha256(f"{q['ts']},{q['rnr']},{TOKEN}".encode()).hexdigest()
            return "hashed" in self.auth_modes and q["hash"] == expected
        return "plain" in self.auth_modes and q.get("token") == TOKEN

    def _bridge(self, path: str, q: dict) -> Reply:
        if not self._auth_ok(q):
            return Reply(401, text="")
        if path == "/info":
            now = dt_util.utcnow().replace(microsecond=0)
            return Reply(json={
                **self.info,
                "uptime": int((now - self.boot).total_seconds()),
                "currentTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
        if path == "/list":
            import copy
            return Reply(json=[copy.deepcopy(d) for d in self.devices.values()] + ["junk"])
        if path == "/log":
            return Reply(json=self.log[: int(q["count"])])
        if path == "/callback/list":
            return Reply(json={"callbacks": [dict(c) for c in self.callbacks]})
        if path == "/callback/add":
            self.callbacks.append({"id": self._callback_id, "url": q["url"]})
            self._callback_id += 1
            return Reply(json={"success": True})
        if path == "/callback/remove":
            self.callbacks = [c for c in self.callbacks if str(c["id"]) != q["id"]]
            return Reply(json={"success": True})
        if path in ("/reboot", "/fwupdate"):
            return Reply(json={"success": True})
        if path == "/lockAction":
            dev = self.devices[int(q["nukiId"])]
            code = int(q["action"])
            last = dev["lastKnownState"]
            if dev["deviceType"] == 2 and code in (4, 5):
                last["mode"] = 3 if code == 4 else 2
            else:
                effect = (OPENER_EFFECT if dev["deviceType"] == 2 else LOCK_EFFECT)[code]
                last["state"], last["stateName"] = effect
            last["timestamp"] = dt_util.utcnow().isoformat()
            return Reply(json={"success": True, "batteryCritical": False})
        return Reply(404, text="not found")

    def _web(self, method: str, path: str, data) -> Reply:
        if path == "/discover/bridges":
            return Reply(json=self.discovery)
        if path == "/smartlock" and method == "GET":
            return Reply(json=self.web)
        match = re.match(r"^/smartlock/(\d+)(/.*)?$", path)
        if not match:
            return Reply(404, text="")
        dev, rest = int(match.group(1)), match.group(2) or ""
        item = next((i for i in self.web if i["smartlockId"] == dev), None)
        if rest == "/auth":
            return Reply(json=self.auths.get(dev, []))
        if rest == "/log":
            return Reply(json=self.web_logs.get(dev, []))
        if rest == "" and method == "GET":
            return Reply(json=item)
        if rest == "/action":
            return Reply(204)
        if rest.startswith("/auth/"):
            for auth in self.auths.get(dev, []):
                if auth["id"] == rest[6:]:
                    auth.update(data)
            return Reply(204)
        section = {"/config": "config", "/advanced/config": "advancedConfig",
                   "/advanced/openerconfig": "openerAdvancedConfig"}.get(rest)
        if section and item is not None:
            item[section] = data
            return Reply(204)
        return Reply(404, text="")


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    """Let Home Assistant find the integration."""


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    """The bridge pacing and retry pauses only make the tests slow."""
    monkeypatch.setattr(nuki, "BRIDGE_MIN_GAP", 0)
    monkeypatch.setattr(nuki, "BRIDGE_BUSY_WAIT", 0)
    monkeypatch.setattr(nuki, "ACTION_RETRY_MIN_WAIT", 0)
    monkeypatch.setattr(nuki, "ACTION_RETRY_FAST_WAIT", 0)


@pytest.fixture
def fake(aioclient_mock) -> FakeNuki:
    fake = FakeNuki()
    for method in ("get", "post", "head"):
        aioclient_mock.request(method, re.compile("."), side_effect=fake)
    return fake


def make_entry(data=None, options=None, **kwargs) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Haustür",
        unique_id=kwargs.pop("unique_id", str(HARDWARE_ID)),
        data={
            "address": BRIDGE,
            "token": TOKEN,
            "web_token": WEB_TOKEN,
            "name": "",
            CONF_WEBHOOK_ID: HOOK_ID,
            **(data or {}),
        },
        options={"hass_url": HASS_URL, "update_seconds": 30, **(options or {})},
        **kwargs,
    )


async def setup_entry(hass, entry=None, **kwargs) -> MockConfigEntry:
    entry = entry or make_entry(**kwargs)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def entry(hass, fake) -> MockConfigEntry:
    """Bridge + web API set up."""
    return await setup_entry(hass)


def entity_id(hass, platform: str, unique_id: str) -> str:
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert found, f"no {platform} entity {unique_id}"
    return found
