"""Comprehensive unit and integration tests for cync_lights reliability fixes.

Runs with Python's standard library (`python3 -m unittest discover -s tests -v`)
by stubbing minimal Home Assistant / aiohttp symbols when those packages are
not installed in the test environment.
"""
from __future__ import annotations

import asyncio
import struct
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure repository root is importable.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _install_ha_and_aiohttp_stubs() -> None:
    """Install lightweight stubs for homeassistant & aiohttp if absent."""
    if "aiohttp" not in sys.modules:
        aiohttp_mod = types.ModuleType("aiohttp")
        aiohttp_mod.ClientSession = object
        aiohttp_mod.ClientResponseError = Exception
        aiohttp_mod.ClientError = Exception
        aiohttp_mod.BasicAuth = lambda u, p: (u, p)
        sys.modules["aiohttp"] = aiohttp_mod

    if "homeassistant" in sys.modules:
        return

    def _pkg(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        mod.__path__ = []
        sys.modules[name] = mod
        return mod

    ha = _pkg("homeassistant")
    const = _pkg("homeassistant.const")
    const.CONF_USERNAME = "username"
    const.CONF_PASSWORD = "password"

    class Platform:
        LIGHT = "light"
        SWITCH = "switch"
        FAN = "fan"

    const.Platform = Platform

    config_entries = _pkg("homeassistant.config_entries")
    config_entries.ConfigEntry = object

    core = _pkg("homeassistant.core")
    core.HomeAssistant = object

    exceptions = _pkg("homeassistant.exceptions")

    class ConfigEntryAuthFailed(Exception):
        pass

    class ConfigEntryNotReady(Exception):
        pass

    exceptions.ConfigEntryAuthFailed = ConfigEntryAuthFailed
    exceptions.ConfigEntryNotReady = ConfigEntryNotReady

    helpers = _pkg("homeassistant.helpers")
    aiohttp_client = _pkg("homeassistant.helpers.aiohttp_client")
    aiohttp_client.async_get_clientsession = lambda hass: None

    entity = _pkg("homeassistant.helpers.entity")
    entity.DeviceInfo = dict

    entity_platform = _pkg("homeassistant.helpers.entity_platform")
    entity_platform.AddEntitiesCallback = object

    update_coord = _pkg("homeassistant.helpers.update_coordinator")

    class UpdateFailed(Exception):
        pass

    class DataUpdateCoordinator:
        def __class_getitem__(cls, item):
            return cls

        def __init__(self, hass, logger, *, name, update_interval=None):
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.last_update_success = True
            self.data = None
            self.update_push_count = 0

        def async_set_updated_data(self, data):
            self.data = data
            self.update_push_count += 1

    class CoordinatorEntity:
        def __class_getitem__(cls, item):
            return cls

        def __init__(self, coordinator):
            self.coordinator = coordinator
            self.ha_write_count = 0

        def async_write_ha_state(self):
            self.ha_write_count += 1

    update_coord.DataUpdateCoordinator = DataUpdateCoordinator
    update_coord.CoordinatorEntity = CoordinatorEntity
    update_coord.UpdateFailed = UpdateFailed

    components = _pkg("homeassistant.components")
    light_mod = _pkg("homeassistant.components.light")
    light_mod.ATTR_BRIGHTNESS = "brightness"
    light_mod.ATTR_COLOR_TEMP_KELVIN = "color_temp_kelvin"
    light_mod.ATTR_RGB_COLOR = "rgb_color"

    class ColorMode:
        ONOFF = "onoff"
        BRIGHTNESS = "brightness"
        COLOR_TEMP = "color_temp"
        RGB = "rgb"

    light_mod.ColorMode = ColorMode
    light_mod.LightEntity = type("LightEntity", (), {})

    switch_mod = _pkg("homeassistant.components.switch")
    switch_mod.SwitchEntity = type("SwitchEntity", (), {})

    fan_mod = _pkg("homeassistant.components.fan")
    fan_mod.FanEntity = type("FanEntity", (), {})

    class FanEntityFeature:
        SET_SPEED = 1

    fan_mod.FanEntityFeature = FanEntityFeature

    util_mod = _pkg("homeassistant.util")
    pct_mod = _pkg("homeassistant.util.percentage")
    pct_mod.percentage_to_ranged_value = lambda rng, pct: rng[0] + (rng[1] - rng[0]) * pct / 100
    pct_mod.ranged_value_to_percentage = lambda rng, val: round(
        (val - rng[0]) / max(1, rng[1] - rng[0]) * 100
    )


_install_ha_and_aiohttp_stubs()

from custom_components.cync_lights import const  # noqa: E402
from custom_components.cync_lights import coordinator as coord_mod  # noqa: E402
from custom_components.cync_lights.coordinator import (  # noqa: E402
    CyncCoordinator,
    CyncDeviceState,
)
from custom_components.cync_lights.fan import CyncFanEntity  # noqa: E402
from custom_components.cync_lights.light import CyncLightEntity  # noqa: E402
from custom_components.cync_lights.local_server import CyncLocalServer  # noqa: E402
from custom_components.cync_lights.switch import CyncSwitchEntity  # noqa: E402
from custom_components.cync_lights.pycync.devices import (  # noqa: E402
    CyncDevice,
    CyncFan,
    CyncHome,
    CyncLight,
    CyncPlug,
    CyncRoom,
    CyncSwitch,
    create_device,
    device_storage,
)
from custom_components.cync_lights.pycync.devices.device_types import DeviceType  # noqa: E402
from custom_components.cync_lights.pycync.exceptions import UnsupportedCapabilityError  # noqa: E402
from custom_components.cync_lights.pycync.tcp import packet_parser  # noqa: E402
from custom_components.cync_lights.pycync.tcp.command_client import CommandClient  # noqa: E402
from custom_components.cync_lights.pycync.tcp.packet import (  # noqa: E402
    MessageType,
    ParsedMessage,
    PipeCommandCode,
    generate_checksum,
)
from custom_components.cync_lights.pycync.tcp.tcp_manager import CyncTcpProtocol  # noqa: E402
from custom_components.cync_lights.pycync.user import User  # noqa: E402


TEST_USER_ID = 99887766
TEST_HOME_ID = 100000


def _make_device(
    device_id: int,
    mesh_id: int,
    name: str,
    device_type_id: int,
    *,
    is_online: bool = True,
    wifi_connected: bool = True,
    command_client: CommandClient | None = None,
) -> CyncDevice:
    return create_device(
        device_info={
            "id": device_id,
            "is_online": is_online,
            "mac": f"{device_id:012X}",
            "product_id": "prod",
            "authorize_code": "auth",
        },
        mesh_device_info={
            "deviceType": device_type_id,
            "deviceID": TEST_HOME_ID + mesh_id,
            "displayName": name,
        },
        home_id=TEST_HOME_ID,
        command_client=command_client,
        wifi_connected=wifi_connected,
    )


def _build_outer_packet(header_byte: int, payload: bytes) -> bytearray:
    return bytearray([header_byte]) + bytearray(struct.pack(">I", len(payload))) + bytearray(payload)


def _build_inner_frame(direction: int, cmd_code: int, data: bytes) -> bytes:
    seq = b"\x01\x01\x00\x00"
    body = bytes([cmd_code]) + struct.pack("<H", len(data)) + data
    chk = bytes([generate_checksum(body)])
    raw = seq + bytes([direction]) + body + chk
    escaped = raw.replace(b"\x7e", b"\x7d\x5e")
    return b"\x7e" + escaped + b"\x7e"


def _build_device_status_packet(
    hub_id: int,
    mesh_id: int,
    is_on: bool,
    brightness: int = 0,
    *,
    outer_header: int = 0x83,
    recently_seen: int = 1,
    color_mode: int = 0xFF,
    rgb: tuple[int, int, int] = (0, 0, 0),
) -> bytearray:
    data = bytearray(19)
    data[0] = 0x60
    data[1:3] = b"\x22\x11"
    data[3:5] = struct.pack("<H", mesh_id)
    data[5:7] = struct.pack("<H", mesh_id)
    data[7:10] = b"\xdb\x11\x02"
    data[10] = recently_seen
    data[11] = 1 if is_on else 0
    data[12] = brightness
    data[13] = color_mode
    data[14:17] = bytes(rgb)
    inner = _build_inner_frame(0xFA, PipeCommandCode.DEVICE_STATUS.value, bytes(data))
    payload = struct.pack(">IHB", hub_id, 0x005F, 0x00) + inner
    return _build_outer_packet(outer_header, payload)


def _build_status_page_packet(
    hub_id: int,
    entries: list[tuple[int, bool, bool, int]],
    *,
    outer_header: int = 0x73,
) -> bytearray:
    """entries: list of (mesh_id, is_online, is_on, brightness)."""
    data = bytearray(b"\x05\x00\x00\x00") + bytearray(struct.pack("<H", len(entries)))
    for mesh_id, is_online, is_on, bri in entries:
        rec = bytearray(24)
        rec[0:2] = struct.pack("<H", mesh_id)
        rec[3] = 1 if is_online else 0
        rec[8] = 1 if is_on else 0
        rec[12] = bri
        rec[16] = 0xFF
        data.extend(rec)
    inner = _build_inner_frame(0xF9, PipeCommandCode.QUERY_DEVICE_STATUS_PAGES.value, bytes(data))
    payload = struct.pack(">IHB", hub_id, 0x02E5, 0x00) + inner
    return _build_outer_packet(outer_header, payload)


def _build_sync_packet(
    hub_id: int,
    entries: list[tuple[int, bool, int]],
) -> bytearray:
    payload = bytearray(struct.pack(">I", hub_id)) + bytearray.fromhex("010106")
    for idx, (mesh_id, is_on, bri) in enumerate(entries):
        rec = bytearray(16)
        rec[0] = mesh_id
        rec[1] = 1 if is_on else 0
        rec[2] = bri
        rec[3] = 0xFF
        payload.append(6 + idx)
        payload.extend(struct.pack(">H", len(rec)))
        payload.extend(rec)
    return _build_outer_packet(0x43, bytes(payload))


class _FakeEntry:
    def __init__(self, options=None):
        self.entry_id = "test_entry"
        self.title = "test@example.com"
        self.version = 1
        self.data = {
            "username": "test@example.com",
            "password": "secret",
            "access_token": "tok",
            "refresh_token": "ref",
            "authorize": "auth",
            "user_id": TEST_USER_ID,
            "expires_at": time.time() + 604800,
        }
        self.options = options or {}


class TestDeviceClassesAndPackets(unittest.TestCase):
    def setUp(self):
        self.user = User("tok", "ref", "auth", TEST_USER_ID, expires_at=time.time() + 3600)
        self.sw_garage = _make_device(857257931, 6, "Garage Lights", 52)
        self.sw_kitchen = _make_device(989933119, 2, "Kitchen Lights", 52)
        self.sw_dimmer = _make_device(857250001, 3, "Dimmer Switch", 48)
        self.plug_lamp = _make_device(1527426306, 15, "Eliana's Lamp", 68)
        self.fan_sw = _make_device(857250002, 4, "Bedroom Fan", 81)
        self.bulb = _make_device(857250003, 5, "Desk Bulb", 137)
        self.home = CyncHome(
            "Home",
            TEST_HOME_ID,
            [
                CyncRoom(
                    "Main",
                    1,
                    TEST_HOME_ID,
                    [],
                    [
                        self.sw_garage,
                        self.sw_kitchen,
                        self.sw_dimmer,
                        self.plug_lamp,
                        self.fan_sw,
                        self.bulb,
                    ],
                )
            ],
            [],
        )
        device_storage.set_user_homes(TEST_USER_ID, [self.home])

    def test_device_classes_and_capabilities(self):
        self.assertIsInstance(self.sw_garage, CyncSwitch)
        self.assertIsInstance(self.sw_dimmer, CyncSwitch)
        self.assertIsInstance(self.plug_lamp, CyncPlug)
        self.assertIsInstance(self.fan_sw, CyncFan)
        self.assertIsInstance(self.bulb, CyncLight)
        self.assertTrue(DeviceType.is_light(73))

        self.assertFalse(self.sw_garage.state_known)
        self.sw_garage.update_state(True, 100, is_online=True)
        self.assertTrue(self.sw_garage.is_on)
        self.assertTrue(self.sw_garage.state_known)
        with self.assertRaises(UnsupportedCapabilityError):
            _ = self.sw_garage.brightness

        self.sw_dimmer.update_state(True, 65)
        self.assertTrue(self.sw_dimmer.is_on)
        self.assertEqual(self.sw_dimmer.brightness, 65)

        self.plug_lamp.update_state(True, is_online=True)
        self.assertTrue(self.plug_lamp.is_on)

        self.fan_sw.update_state(True, 75)
        self.assertTrue(self.fan_sw.is_on)
        self.assertEqual(self.fan_sw.brightness, 75)

    def test_captured_pipe_sync_device_status_updates_switch_plug_and_light(self):
        # Real OpenCync PR #25 capture (hub ID replaced with self.plug_lamp.device_id):
        # mesh ID 6 (Garage Lights, type 52 switch) -> ON.
        hub_hex = struct.pack(">I", self.plug_lamp.device_id).hex()
        raw_on = bytearray.fromhex(
            f"8300000025{hub_hex}005f007e09010000fadb130060221106000600db1102010105ff0000000000817e"
        )
        msg = packet_parser.parse_packet(raw_on, TEST_USER_ID)
        self.assertEqual(msg.message_type, MessageType.PIPE_SYNC.value)
        self.assertEqual(msg.command_code, PipeCommandCode.DEVICE_STATUS.value)
        self.assertIn(self.sw_garage.device_id, msg.data)
        self.assertTrue(self.sw_garage.is_on)

        # Turn OFF capture for same mesh ID 6.
        raw_off = bytearray.fromhex(
            f"8300000025{hub_hex}0068007e11010000fadb130068221106000600db1102010005ff0000000000887e"
        )
        msg_off = packet_parser.parse_packet(raw_off, TEST_USER_ID)
        self.assertIn(self.sw_garage.device_id, msg_off.data)
        self.assertFalse(self.sw_garage.is_on)

        # Non-status 0xdb payload (22 33 ... ea 11 ...) is ignored without error.
        raw_other = bytearray.fromhex(
            f"8300000026{hub_hex}005e007e29000000fadb14001d22330f00ffffea11020fa10108010000000000257e"
        )
        msg_other = packet_parser.parse_packet(raw_other, TEST_USER_ID)
        self.assertEqual(msg_other.data, {})

        # Also test 0x73 (PIPE) carrying 0xdb for a plug (mesh 15).
        pkt_plug = _build_device_status_packet(
            self.plug_lamp.device_id, 15, True, 0, outer_header=0x73
        )
        msg_plug = packet_parser.parse_packet(pkt_plug, TEST_USER_ID)
        self.assertEqual(msg_plug.message_type, MessageType.PIPE.value)
        self.assertEqual(msg_plug.command_code, PipeCommandCode.DEVICE_STATUS.value)
        self.assertTrue(self.plug_lamp.is_on)

    def test_status_pages_in_both_pipe_and_pipe_sync_update_switches_and_plugs(self):
        # Deliver a 0x52 status page inside 0x83 PIPE_SYNC (as Cync cloud does in practice!)
        # including an unknown mesh ID (99) in the middle.
        pkt = _build_status_page_packet(
            self.plug_lamp.device_id,
            [
                (6, True, True, 0),    # Garage Lights (type 52) ON
                (99, True, True, 50),  # Unknown mesh ID -> skipped
                (15, True, True, 0),   # Eliana's Lamp (type 68 plug) ON
                (3, True, True, 70),   # Dimmer Switch (type 48) ON @ 70
                (2, True, False, 0),   # Kitchen Lights (type 52) OFF
            ],
            outer_header=0x83,
        )
        msg = packet_parser.parse_packet(pkt, TEST_USER_ID)
        self.assertEqual(msg.message_type, MessageType.PIPE_SYNC.value)
        self.assertEqual(msg.command_code, PipeCommandCode.QUERY_DEVICE_STATUS_PAGES.value)
        self.assertEqual(
            set(msg.data.keys()),
            {
                self.sw_garage.device_id,
                self.plug_lamp.device_id,
                self.sw_dimmer.device_id,
                self.sw_kitchen.device_id,
            },
        )
        self.assertTrue(self.sw_garage.is_on)
        self.assertTrue(self.plug_lamp.is_on)
        self.assertTrue(self.sw_dimmer.is_on)
        self.assertEqual(self.sw_dimmer.brightness, 70)
        self.assertFalse(self.sw_kitchen.is_on)

        # Non-page 0x52 payload must return empty dict without crashing.
        for bad_hex in (
            "1622331100ffffea110211a10101010000000000",
            "4501001100ffffea110211a10101010000000000",
        ):
            self.assertEqual(
                packet_parser._parse_device_status_pages_command(
                    bytearray.fromhex(bad_hex), [self.sw_garage]
                ),
                {},
            )

    def test_multi_entry_sync_updates_every_switch_and_plug(self):
        # Multi-entry 0x43 SYNC (mesh 6 = Garage switch ON, mesh 2 = Kitchen switch ON,
        # unknown mesh 99 skipped, mesh 15 = plug ON).
        pkt = _build_sync_packet(
            self.plug_lamp.device_id,
            [(6, True, 100), (99, True, 50), (2, True, 100), (15, True, 0)],
        )
        msg = packet_parser.parse_packet(pkt, TEST_USER_ID)
        self.assertEqual(msg.message_type, MessageType.SYNC.value)
        self.assertEqual(
            set(msg.data.keys()),
            {self.sw_garage.device_id, self.sw_kitchen.device_id, self.plug_lamp.device_id},
        )
        self.assertTrue(self.sw_garage.is_on)
        self.assertTrue(self.sw_kitchen.is_on)
        self.assertTrue(self.plug_lamp.is_on)

    def test_pipe_ack_nack_and_ping_parsing(self):
        ack_pkt = _build_outer_packet(
            0x7B, struct.pack(">IHB", self.sw_garage.device_id, 0x0042, 0x00)
        )
        msg = packet_parser.parse_packet(ack_pkt, TEST_USER_ID)
        self.assertEqual(msg.message_type, MessageType.PIPE.value)
        self.assertTrue(msg.is_response)
        self.assertIsNone(msg.command_code)
        self.assertEqual(msg.data, {"seq": 0x0042, "status": 0})

        nack_pkt = _build_outer_packet(
            0x78, struct.pack(">IHB", self.sw_garage.device_id, 0x0043, 0x01)
        )
        msg_nack = packet_parser.parse_packet(nack_pkt, TEST_USER_ID)
        self.assertEqual(msg_nack.data, {"seq": 0x0043, "status": 1})

        pong_pkt = bytearray.fromhex("d800000000")
        msg_pong = packet_parser.parse_packet(pong_pkt, TEST_USER_ID)
        self.assertEqual(msg_pong.message_type, MessageType.PING.value)

    def test_tcp_stream_reassembly_across_fragmented_chunks(self):
        queue: asyncio.Queue = asyncio.Queue()
        errors: list[str] = []
        proto = CyncTcpProtocol(queue, self.user, on_parse_error=errors.append)
        proto.connection_made(MagicMock())

        pkt1 = bytes(_build_device_status_packet(self.plug_lamp.device_id, 6, True, 0))
        pkt2 = bytes(_build_sync_packet(self.plug_lamp.device_id, [(2, True, 100), (15, True, 0)]))
        stream = pkt1 + pkt2

        # Deliver byte-by-byte to stress header and payload reassembly.
        for b in stream:
            proto.data_received(bytes([b]))

        self.assertEqual(errors, [])
        self.assertEqual(queue.qsize(), 2)
        m1 = queue.get_nowait()
        m2 = queue.get_nowait()
        self.assertEqual(m1.message_type, MessageType.PIPE_SYNC.value)
        self.assertEqual(m2.message_type, MessageType.SYNC.value)
        self.assertTrue(self.sw_garage.is_on)
        self.assertTrue(self.sw_kitchen.is_on)
        self.assertTrue(self.plug_lamp.is_on)

    def test_local_server_parses_pipe_sync_0xdb_and_multi_entry_sync(self):
        received: list[tuple] = []
        srv = CyncLocalServer(
            "cert", "key", state_callback=lambda *args: received.append(args)
        )

        # Feed 0x83 PIPE_SYNC (strip 5-byte outer header, matching _handle).
        pkt_db = bytes(_build_device_status_packet(self.plug_lamp.device_id, 6, True, 42))
        srv._parse_pipe(pkt_db[5:], self.plug_lamp.device_id)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0], 6)
        self.assertTrue(received[0][1])
        self.assertEqual(received[0][2], 42)

        # Feed multi-entry 0x43 SYNC.
        received.clear()
        pkt_sync = bytes(_build_sync_packet(self.plug_lamp.device_id, [(6, False, 0), (2, True, 100)]))
        srv._parse_sync(pkt_sync[5:], self.plug_lamp.device_id)
        self.assertEqual(len(received), 2)
        self.assertEqual((received[0][0], received[0][1]), (6, False))
        self.assertEqual((received[1][0], received[1][1]), (2, True))


class TestCommandClientRoutingAndStatus(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.user = User("tok", "ref", "auth", TEST_USER_ID, expires_at=time.time() + 3600)
        self.client = CommandClient(self.user)
        self.client._device_statuses_updated = True
        self.client._tcp_manager = AsyncMock()
        self._seq = 100

        async def _fake_set_power(hub, mesh_id, is_on):
            self._seq += 1
            return self._seq

        self.client._tcp_manager.set_power_state.side_effect = _fake_set_power

        self.sw1 = _make_device(857253799, 1, "Dining Room", 52, command_client=self.client)
        self.sw2 = _make_device(857257931, 6, "Garage Lights", 52, command_client=self.client)
        self.sw3 = _make_device(989933119, 2, "Kitchen Lights", 52, command_client=self.client)
        self.sw4 = _make_device(989937176, 3, "Basement", 52, command_client=self.client)
        self.plug = _make_device(1527426306, 15, "Eliana's Lamp", 68, command_client=self.client)
        self.home = CyncHome(
            "Home",
            TEST_HOME_ID,
            [CyncRoom("Main", 1, TEST_HOME_ID, [], [self.sw1, self.sw2, self.sw3, self.sw4, self.plug])],
            [],
        )
        device_storage.set_user_homes(TEST_USER_ID, [self.home])

    async def test_target_first_and_escalating_multi_hub_commands(self):
        # Attempt 1 for Garage Lights (Wi-Fi switch): goes DIRECTLY to Garage Lights!
        await self.client.set_power_state(self.sw2, False, attempt=1)
        hubs_a1 = [c.args[0] for c in self.client._tcp_manager.set_power_state.await_args_list]
        self.assertEqual(hubs_a1, [self.sw2])

        # Attempt 2: Garage Lights + a secondary hub.
        self.client._tcp_manager.set_power_state.reset_mock()
        await self.client.set_power_state(self.sw2, False, attempt=2)
        hubs_a2 = [c.args[0] for c in self.client._tcp_manager.set_power_state.await_args_list]
        self.assertEqual(len(hubs_a2), 2)
        self.assertEqual(hubs_a2[0], self.sw2)
        self.assertNotEqual(hubs_a2[1], self.sw2)

        # Attempt 3: Garage Lights + fresh hubs.
        self.client._tcp_manager.set_power_state.reset_mock()
        await self.client.set_power_state(self.sw2, False, attempt=3)
        hubs_a3 = [c.args[0] for c in self.client._tcp_manager.set_power_state.await_args_list]
        self.assertEqual(hubs_a3[0], self.sw2)
        self.assertGreaterEqual(len(hubs_a3), 3)

    async def test_status_query_prioritizes_plug_and_learns_responsive_hub_without_marking_offline(self):
        # Before any 0x52 reply, update_mesh_devices prioritizes non-switch hubs (Eliana's Lamp plug first!).
        await self.client.update_mesh_devices()
        queried = self.client._tcp_manager.update_mesh_devices.await_args.args[0]
        self.assertEqual(queried[0], self.plug)

        # Now simulate Eliana's Lamp answering 0x52 via 0x83 PIPE_SYNC with only 2 of 5 devices.
        received = []
        device_storage.set_user_device_callback(TEST_USER_ID, received.append)
        pkt = _build_status_page_packet(
            self.plug.device_id,
            [(6, True, True, 0), (15, True, False, 0)],
            outer_header=0x83,
        )
        msg = packet_parser.parse_packet(pkt, TEST_USER_ID)
        await self.client.on_message_received(msg)

        # Must record status_response, remember Eliana's Lamp as responsive, and NOT mark unlisted devices offline!
        self.assertEqual(self.client.status_responses, 1)
        self.assertEqual(self.client.status_responsive_hubs, [self.plug.device_id])
        self.assertTrue(self.sw1.is_online)
        self.assertTrue(self.sw3.is_online)
        self.assertTrue(self.sw4.is_online)
        self.assertEqual(len(received), 1)

        # Subsequent polls target the known responsive hub directly.
        self.client._tcp_manager.update_mesh_devices.reset_mock()
        await self.client.update_mesh_devices()
        queried2 = self.client._tcp_manager.update_mesh_devices.await_args.args[0]
        self.assertEqual(queried2, [self.plug])

    async def test_pipe_nack_resolves_ack_waiter_as_all_rejected(self):
        sent = await self.client.set_power_state(self.sw2, False, attempt=1)
        hub_id, seq = sent[0]

        async def _deliver_nack():
            await asyncio.sleep(0.01)
            nack = packet_parser.parse_packet(
                _build_outer_packet(0x7B, struct.pack(">IHB", hub_id, seq, 0x01)),
                TEST_USER_ID,
            )
            await self.client.on_message_received(nack)

        t = asyncio.create_task(_deliver_nack())
        any_accepted, all_rejected = await self.client.wait_for_command_ack(sent, timeout=1.0)
        await t
        self.assertFalse(any_accepted)
        self.assertTrue(all_rejected)
        self.assertEqual(self.client.command_nacks, 1)


class TestCoordinatorVerificationRetriesAndFlips(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Speed up timing constants for fast deterministic tests.
        self._patches = [
            patch.object(coord_mod, "COMMAND_QUERY_DELAY", 0.06),
            patch.object(coord_mod, "COMMAND_CONFIRM_TIMEOUT", 0.14),
            patch.object(coord_mod, "COMMAND_ECHO_GRACE_SECONDS", 0.03),
            patch.object(coord_mod, "COMMAND_MISMATCH_RETRY_DELAY", 0.01),
            patch.object(coord_mod, "COMMAND_INLINE_ATTEMPTS", 3),
            patch.object(coord_mod, "COMMAND_MAX_ATTEMPTS", 5),
        ]
        for p in self._patches:
            p.start()

        self.user = User("tok", "ref", "auth", TEST_USER_ID, expires_at=time.time() + 3600)
        self.cc = CommandClient(self.user)
        self.cc._device_statuses_updated = True
        self.cc._tcp_manager = AsyncMock()
        self._seq = 1

        async def _fake_power(hub, mesh_id, is_on):
            self._seq += 1
            return self._seq

        async def _fake_bri(hub, mesh_id, bri):
            self._seq += 1
            return self._seq

        self.cc._tcp_manager.set_power_state.side_effect = _fake_power
        self.cc._tcp_manager.set_brightness.side_effect = _fake_bri

        self.sw_garage = _make_device(857257931, 6, "Garage Lights", 52, command_client=self.cc)
        self.plug_lamp = _make_device(1527426306, 15, "Eliana's Lamp", 68, command_client=self.cc)
        self.dimmer = _make_device(857250001, 3, "Living Dimmer", 48, command_client=self.cc)
        self.home = CyncHome(
            "Home",
            TEST_HOME_ID,
            [CyncRoom("Main", 1, TEST_HOME_ID, [], [self.sw_garage, self.plug_lamp, self.dimmer])],
            [],
        )
        device_storage.set_user_homes(TEST_USER_ID, [self.home])

        self.entry = _FakeEntry()
        self.coordinator = CyncCoordinator(MagicMock(), self.entry)
        self.fake_cync = MagicMock()
        self.fake_cync.get_devices.return_value = [self.sw_garage, self.plug_lamp, self.dimmer]
        self.fake_cync.request_device_state = AsyncMock()
        self.fake_cync.update_device_states = MagicMock()
        self.fake_cync.seconds_since_last_data.return_value = 5.0
        self.fake_cync.diagnostics.return_value = {
            "probe_responses": 3,
            "status_responses": 1,
            "sync_pushes": 0,
            "device_status_pushes": 0,
        }
        self.fake_cync.shut_down = AsyncMock()
        self.coordinator._cync = self.fake_cync
        self.coordinator._connected_at = time.monotonic() - 60
        self.coordinator._load_devices()
        device_storage.set_user_device_callback(TEST_USER_ID, self.coordinator._handle_state_update)

        self.light_garage = CyncLightEntity(self.coordinator, self.sw_garage.device_id)
        self.switch_lamp = CyncSwitchEntity(self.coordinator, self.plug_lamp.device_id)
        self.light_dimmer = CyncLightEntity(self.coordinator, self.dimmer.device_id)

    async def asyncTearDown(self):
        await self.coordinator.async_shutdown_connection()
        for p in self._patches:
            p.stop()

    async def _push_device_status(self, mesh_id: int, is_on: bool, brightness: int = 0):
        pkt = _build_device_status_packet(self.plug_lamp.device_id, mesh_id, is_on, brightness)
        msg = packet_parser.parse_packet(pkt, TEST_USER_ID)
        await self.cc.on_message_received(msg)

    async def _push_sync(self, mesh_id: int, is_on: bool, brightness: int = 0):
        pkt = _build_sync_packet(self.plug_lamp.device_id, [(mesh_id, is_on, brightness)])
        msg = packet_parser.parse_packet(pkt, TEST_USER_ID)
        await self.cc.on_message_received(msg)

    async def test_physical_flips_on_switch_and_plug_register_immediately(self):
        self.assertFalse(self.light_garage.is_on)
        self.assertFalse(self.switch_lamp.is_on)

        # Physical flip ON on type 52 wall switch via 0x83 PIPE_SYNC (0xdb)
        await self._push_device_status(6, True)
        self.assertTrue(self.light_garage.is_on)
        self.assertTrue(self.coordinator.devices[self.sw_garage.device_id].confirmed_power)
        self.assertGreater(self.coordinator.devices[self.sw_garage.device_id].last_change, 0.0)

        # Physical flip OFF on type 52 wall switch via 0x43 SYNC
        await self._push_sync(6, False)
        self.assertFalse(self.light_garage.is_on)
        self.assertFalse(self.coordinator.devices[self.sw_garage.device_id].confirmed_power)

        # Physical flip ON on type 68 plug via 0x43 SYNC
        await self._push_sync(15, True)
        self.assertTrue(self.switch_lamp.is_on)

    async def test_turn_off_confirmed_on_first_attempt_and_physical_flip_right_after_registers(self):
        await self._push_device_status(6, True)
        self.assertTrue(self.light_garage.is_on)

        async def _confirm_fast():
            await asyncio.sleep(0.015)
            await self._push_device_status(6, False)

        t = asyncio.create_task(_confirm_fast())
        await self.light_garage.async_turn_off()
        await t

        self.assertFalse(self.light_garage.is_on)
        self.assertEqual(self.coordinator._cmd_stats["confirmed_first_try"], 1)
        self.assertEqual(self.cc._tcp_manager.set_power_state.await_count, 1)

        # Physical flip back ON immediately after confirmation MUST NOT be suppressed!
        await self._push_device_status(6, True)
        self.assertTrue(self.light_garage.is_on)

    async def test_light_stays_on_triggers_state_query_and_retries_until_off(self):
        # Light starts ON.
        await self._push_device_status(6, True)
        self.assertTrue(self.light_garage.is_on)

        calls = 0

        async def _flaky_power(hub, mesh_id, is_on):
            nonlocal calls
            calls += 1
            self._seq += 1
            # Attempt 1 (calls == 1): silently dropped! Light stays ON.
            # Attempt 2 sends to 2 hubs (calls == 2, 3): light finally turns OFF!
            if calls == 2:
                asyncio.get_running_loop().call_later(
                    0.015,
                    lambda: asyncio.create_task(self._push_device_status(6, False)),
                )
            return self._seq

        self.cc._tcp_manager.set_power_state.side_effect = _flaky_power

        # When active verification query runs during attempt 1, report light STILL ON!
        async def _query_still_on(dev):
            if calls == 1:
                await self._push_device_status(6, True)

        self.fake_cync.request_device_state.side_effect = _query_still_on

        await self.light_garage.async_turn_off()

        self.assertFalse(self.light_garage.is_on)
        self.assertGreaterEqual(calls, 2)
        self.assertGreaterEqual(self.fake_cync.request_device_state.await_count, 1)
        self.assertEqual(self.coordinator._cmd_stats["confirmed_after_retry"], 1)

    async def test_brief_pre_command_echo_ignored_without_spurious_retry(self):
        await self._push_device_status(6, True)

        async def _echo_then_confirm():
            # Stale pre-command power=True arrives 5ms after send (< 30ms grace window)
            await asyncio.sleep(0.005)
            await self._push_device_status(6, True)
            # Real confirmation arrives 20ms later
            await asyncio.sleep(0.015)
            await self._push_device_status(6, False)

        t = asyncio.create_task(_echo_then_confirm())
        await self.light_garage.async_turn_off()
        await t

        self.assertFalse(self.light_garage.is_on)
        self.assertEqual(self.coordinator._cmd_stats["confirmed_first_try"], 1)
        self.assertEqual(self.cc._tcp_manager.set_power_state.await_count, 1)

    async def test_background_retry_completes_on_attempt_4(self):
        await self._push_device_status(6, True)

        attempt_waves = 0
        orig_select = self.cc._select_command_hubs

        async def _track_attempt(home, target, attempt=1):
            nonlocal attempt_waves
            attempt_waves = max(attempt_waves, attempt)
            if attempt == 4:
                asyncio.get_running_loop().call_later(
                    0.015,
                    lambda: asyncio.create_task(self._push_device_status(6, False)),
                )
            return await orig_select(home, target, attempt)

        with patch.object(self.cc, "_select_command_hubs", side_effect=_track_attempt):
            await self.light_garage.async_turn_off()
            # Inline attempts 1-3 did not confirm -> light must NOT lie and show OFF yet!
            self.assertTrue(self.light_garage.is_on)
            # Wait for background attempt 4 to finish.
            bg_task = self.coordinator._retry_tasks.get(self.sw_garage.device_id)
            self.assertIsNotNone(bg_task)
            await asyncio.wait_for(bg_task, timeout=2.0)

        self.assertEqual(attempt_waves, 4)
        self.assertFalse(self.light_garage.is_on)
        self.assertEqual(self.coordinator._cmd_stats["confirmed_after_retry"], 1)

    async def test_exhausted_retries_keeps_real_hardware_state_on(self):
        await self._push_device_status(6, True)

        # Every active state query reports light is STILL ON.
        async def _always_on(dev):
            await self._push_device_status(6, True)

        self.fake_cync.request_device_state.side_effect = _always_on

        await self.light_garage.async_turn_off()
        bg_task = self.coordinator._retry_tasks.get(self.sw_garage.device_id)
        if bg_task is not None:
            await asyncio.wait_for(bg_task, timeout=2.0)

        # Must accurately reflect that the light is STILL ON!
        self.assertTrue(self.light_garage.is_on)
        self.assertEqual(self.coordinator._cmd_stats["failed"], 1)

    async def test_superseded_command_cancels_stale_retries(self):
        await self._push_device_status(6, True)

        off_task = asyncio.create_task(self.light_garage.async_turn_off())
        await asyncio.sleep(0.02)

        # User immediately decides they want it ON instead.
        async def _confirm_on():
            await asyncio.sleep(0.015)
            await self._push_device_status(6, True)

        conf_task = asyncio.create_task(_confirm_on())
        await self.light_garage.async_turn_on()
        await conf_task
        await asyncio.wait_for(off_task, timeout=1.0)

        self.assertTrue(self.light_garage.is_on)
        self.assertNotIn(self.sw_garage.device_id, self.coordinator._retry_tasks)

    async def test_dimmer_verifies_brightness_and_wakes_off_light(self):
        self.assertFalse(self.light_dimmer.is_on)

        async def _confirm_dimmer():
            await asyncio.sleep(0.015)
            await self._push_device_status(3, True, 50)

        t = asyncio.create_task(_confirm_dimmer())
        await self.light_dimmer.async_turn_on(brightness=128)  # 128/255 ~= 50%
        await t

        self.assertTrue(self.light_dimmer.is_on)
        self.assertEqual(self.coordinator.devices[self.dimmer.device_id].brightness, 50)
        # Must have sent BOTH power-on and brightness to wake the off dimmer/bulb.
        self.assertGreaterEqual(self.cc._tcp_manager.set_power_state.await_count, 1)
        self.assertGreaterEqual(self.cc._tcp_manager.set_brightness.await_count, 1)

    async def test_healthy_idle_connection_does_not_reconnect_storm_and_dead_socket_does(self):
        self.coordinator._async_reconnect = AsyncMock()
        self.coordinator._last_push = time.monotonic() - 400  # 400s idle

        # Case 1: Healthy idle connection (PING pongs flowing: 10s ago, status_responses=0) -> NO reconnect!
        self.fake_cync.seconds_since_last_data.return_value = 10.0
        self.fake_cync.diagnostics.return_value = {"probe_responses": 13, "status_responses": 0}
        await self.coordinator._async_update_data()
        self.coordinator._async_reconnect.assert_not_awaited()
        self.fake_cync.update_device_states.assert_called_once()

        # Case 2: Dead socket (no bytes at all for 130s > SERVER_SILENCE_SECONDS) -> RECONNECT!
        self.fake_cync.seconds_since_last_data.return_value = 130.0
        await self.coordinator._async_update_data()
        self.coordinator._async_reconnect.assert_awaited_once()

        # Case 3: Previously working status polling stopped answering for >300s -> RECONNECT!
        self.coordinator._async_reconnect.reset_mock()
        self.fake_cync.seconds_since_last_data.return_value = 10.0
        self.fake_cync.diagnostics.return_value = {"probe_responses": 13, "status_responses": 5}
        await self.coordinator._async_update_data()
        self.coordinator._async_reconnect.assert_awaited_once()

    async def test_reconnect_preserves_existing_power_state_until_live_packet_arrives(self):
        await self._push_device_status(6, True)
        self.assertTrue(self.coordinator.devices[self.sw_garage.device_id].power)

        # Simulate reconnect creating fresh CyncSwitch objects with default is_on=False, state_known=False.
        fresh_garage = _make_device(857257931, 6, "Garage Lights", 52, command_client=self.cc)
        fresh_lamp = _make_device(1527426306, 15, "Eliana's Lamp", 68, command_client=self.cc)
        fresh_dimmer = _make_device(857250001, 3, "Living Dimmer", 48, command_client=self.cc)
        self.fake_cync.get_devices.return_value = [fresh_garage, fresh_lamp, fresh_dimmer]

        self.coordinator._load_devices()
        # Power state must be preserved until a live packet contradicts it!
        self.assertTrue(self.coordinator.devices[self.sw_garage.device_id].power)
        self.assertTrue(fresh_garage.is_on)

    async def test_hub_nack_escalates_immediately_without_waiting_query_delay(self):
        await self._push_device_status(6, True)

        attempt_times: list[float] = []
        calls = 0

        async def _nack_first_then_succeed(hub, mesh_id, is_on):
            nonlocal calls
            calls += 1
            self._seq += 1
            seq = self._seq
            attempt_times.append(time.monotonic())
            if calls == 1:
                # Immediately NACK attempt 1 with status=0x01
                asyncio.get_running_loop().call_later(
                    0.01,
                    lambda s=seq, hid=hub.device_id: asyncio.create_task(
                        self.cc.on_message_received(
                            packet_parser.parse_packet(
                                _build_outer_packet(0x7B, struct.pack(">IHB", hid, s, 0x01)),
                                TEST_USER_ID,
                            )
                        )
                    ),
                )
            elif calls == 2:
                asyncio.get_running_loop().call_later(
                    0.01,
                    lambda: asyncio.create_task(self._push_device_status(6, False)),
                )
            return seq

        self.cc._tcp_manager.set_power_state.side_effect = _nack_first_then_succeed

        # Use a large COMMAND_QUERY_DELAY (0.8s) to prove NACK breaks out early (<0.2s).
        with patch.object(coord_mod, "COMMAND_QUERY_DELAY", 0.8):
            start = time.monotonic()
            await self.light_garage.async_turn_off()
            elapsed = time.monotonic() - start

        self.assertFalse(self.light_garage.is_on)
        self.assertLess(elapsed, 0.35)
        self.assertEqual(self.coordinator._cmd_stats["confirmed_after_retry"], 1)

    async def test_local_command_falls_back_to_cloud_on_attempt_3(self):
        await self._push_device_status(6, True)
        fake_local = MagicMock()
        fake_local.connected_device_ids = [self.sw_garage.device_id]
        self.coordinator._local_server = fake_local

        # Local attempts 1 & 2 never answer; cloud attempt 3 confirms OFF!
        async def _cloud_confirms(hub, mesh_id, is_on):
            self._seq += 1
            asyncio.get_running_loop().call_later(
                0.01,
                lambda: asyncio.create_task(self._push_device_status(6, False)),
            )
            return self._seq

        self.cc._tcp_manager.set_power_state.side_effect = _cloud_confirms

        await self.light_garage.async_turn_off()
        self.assertFalse(self.light_garage.is_on)
        self.assertGreaterEqual(fake_local.set_power.call_count, 2)
        self.assertGreaterEqual(self.cc._tcp_manager.set_power_state.await_count, 1)

    async def test_fan_entity_turn_on_speed_and_turn_off(self):
        fan_dev = _make_device(857250099, 9, "Ceiling Fan", 116, command_client=self.cc)
        self.home.rooms[0].devices.append(fan_dev)
        self.fake_cync.get_devices.return_value = [
            self.sw_garage,
            self.plug_lamp,
            self.dimmer,
            fan_dev,
        ]
        self.coordinator._load_devices()
        fan_entity = CyncFanEntity(self.coordinator, fan_dev.device_id)

        async def _confirm_fan_speed():
            await asyncio.sleep(0.015)
            await self._push_device_status(9, True, 50)

        t = asyncio.create_task(_confirm_fan_speed())
        await fan_entity.async_set_percentage(50)
        await t
        self.assertTrue(fan_entity.is_on)
        self.assertEqual(self.coordinator.devices[fan_dev.device_id].brightness, 50)

        async def _confirm_fan_off():
            await asyncio.sleep(0.015)
            await self._push_device_status(9, False, 0)

        t2 = asyncio.create_task(_confirm_fan_off())
        await fan_entity.async_turn_off()
        await t2
        self.assertFalse(fan_entity.is_on)

    async def test_concurrent_multi_device_turn_off(self):
        await self._push_device_status(6, True)
        await self._push_device_status(15, True)
        await self._push_device_status(3, True, 80)

        async def _confirm_all():
            await asyncio.sleep(0.015)
            await self._push_device_status(6, False)
            await self._push_device_status(15, False)
            await self._push_device_status(3, False, 0)

        t = asyncio.create_task(_confirm_all())
        await asyncio.gather(
            self.light_garage.async_turn_off(),
            self.switch_lamp.async_turn_off(),
            self.light_dimmer.async_turn_off(),
        )
        await t

        self.assertFalse(self.light_garage.is_on)
        self.assertFalse(self.switch_lamp.is_on)
        self.assertFalse(self.light_dimmer.is_on)
        self.assertEqual(self.coordinator._cmd_stats["confirmed_first_try"], 3)

    async def test_diagnostics_snapshot_is_json_serializable_and_complete(self):
        import json

        await self._push_device_status(6, True)
        snap = self.coordinator.diagnostics_snapshot()
        encoded = json.dumps(snap)
        decoded = json.loads(encoded)
        self.assertIn("command_stats", decoded["connection"])
        self.assertIn("last_server_data_s_ago", decoded["connection"])
        garage_rec = next(d for d in decoded["devices"] if d["switch_id"] == self.sw_garage.device_id)
        self.assertEqual(garage_rec["mesh_id"], 6)
        self.assertTrue(garage_rec["confirmed_power"])
        self.assertIsNotNone(garage_rec["last_confirmed_s_ago"])


class TestPlatformClassificationIssue10(unittest.IsolatedAsyncioTestCase):
    async def test_light_strips_71_to_76_are_lights_and_plugs_64_to_69_111_172_are_switches(self):
        from custom_components.cync_lights import light as light_platform
        from custom_components.cync_lights import switch as switch_platform
        from homeassistant.components.light import ColorMode

        # Independent ground truth from Issue #10:
        # 71-76 are indoor strips, outdoor neon strips, and cafe string lights.
        # 64-69, 111, 172 are plugs.
        strip_ids = [71, 72, 73, 74, 75, 76]
        plug_ids = [64, 65, 66, 67, 68, 69, 111, 172]

        devices = []
        for idx, tid in enumerate(strip_ids + plug_ids, start=1):
            devices.append(
                _make_device(700000 + tid, idx, f"Device {tid}", tid, is_online=True)
            )

        entry = _FakeEntry()
        hass = MagicMock()
        coordinator = CyncCoordinator(hass, entry)
        fake_cync = MagicMock()
        fake_cync.get_devices.return_value = devices
        coordinator._cync = fake_cync
        coordinator._load_devices()
        hass.data = {const.DOMAIN: {entry.entry_id: coordinator}}

        added_lights: list[CyncLightEntity] = []
        added_switches: list[CyncSwitchEntity] = []
        await light_platform.async_setup_entry(hass, entry, added_lights.extend)
        await switch_platform.async_setup_entry(hass, entry, added_switches.extend)

        light_type_ids = {
            coordinator.devices[e._switch_id].device_type for e in added_lights
        }
        switch_type_ids = {
            coordinator.devices[e._switch_id].device_type for e in added_switches
        }

        self.assertEqual(light_type_ids, set(strip_ids))
        self.assertEqual(switch_type_ids, set(plug_ids))

        # Every strip/cafe light must expose RGB and COLOR_TEMP modes (not plain switch).
        for entity in added_lights:
            self.assertIn(ColorMode.RGB, entity._attr_supported_color_modes)
            self.assertIn(ColorMode.COLOR_TEMP, entity._attr_supported_color_modes)

    async def test_type_64_plug_stays_on_across_status_page_and_sync_refreshes(self):
        user = User("tok", "ref", "auth", TEST_USER_ID, expires_at=time.time() + 3600)
        cc = CommandClient(user)
        cc._device_statuses_updated = True
        plug64 = _make_device(640001, 10, "Gen1 Plug", 64, command_client=cc)
        home = CyncHome("Home", TEST_HOME_ID, [CyncRoom("Room", 1, TEST_HOME_ID, [], [plug64])], [])
        device_storage.set_user_homes(TEST_USER_ID, [home])

        entry = _FakeEntry()
        coordinator = CyncCoordinator(MagicMock(), entry)
        fake_cync = MagicMock()
        fake_cync.get_devices.return_value = [plug64]
        coordinator._cync = fake_cync
        coordinator._load_devices()
        device_storage.set_user_device_callback(TEST_USER_ID, coordinator._handle_state_update)
        switch_entity = CyncSwitchEntity(coordinator, plug64.device_id)

        # Status page reports type-64 plug ON.
        page_pkt = _build_status_page_packet(plug64.device_id, [(10, True, True, 0)])
        await cc.on_message_received(packet_parser.parse_packet(page_pkt, TEST_USER_ID))
        self.assertTrue(switch_entity.is_on)

        # Subsequent SYNC refresh still reporting ON must NOT flip it back to OFF.
        sync_pkt = _build_sync_packet(plug64.device_id, [(10, True, 0)])
        await cc.on_message_received(packet_parser.parse_packet(sync_pkt, TEST_USER_ID))
        self.assertTrue(switch_entity.is_on)


class TestTcpManagerLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_without_login_does_not_hang(self):
        from custom_components.cync_lights.pycync.tcp.tcp_manager import TcpManager

        user = User("tok", "ref", "auth", TEST_USER_ID, expires_at=time.time() + 3600)
        with patch.object(TcpManager, "_establish_tcp_connection", new=AsyncMock(side_effect=OSError("offline"))):
            mgr = TcpManager(user, AsyncMock())
            await asyncio.sleep(0.02)
            # Must finish promptly without waiting for login acknowledge.
            await asyncio.wait_for(mgr.shut_down(), timeout=1.0)
            self.assertTrue(mgr._shutting_down)


if __name__ == "__main__":
    unittest.main()
