"""
The proverbial "beating heart" of the Cync client.
This client listens for device state changes and updates them accordingly, and also handles sending all device action commands.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import time
from typing import TYPE_CHECKING

from .packet import MessageType, ParsedMessage, PipeCommandCode
from .tcp_manager import TcpManager
from ..devices.controllable import CyncControllable
from ..devices.device_types import DeviceType
from ..exceptions import NoHubConnectedError, CyncError
from ..devices.capabilities import CyncCapability
from ..devices import device_storage
from ..user import User

if TYPE_CHECKING:
    from ..devices import CyncDevice
    from ..devices.groups import CyncHome


# How long to wait for the initial device probe to report at least one
# Wi-Fi-connected device before falling back to cloud-reported online proxies
# or giving up on a mesh state query.
HUB_PROBE_TIMEOUT_SECONDS = 15
HUB_COMMAND_PROBE_WAIT_SECONDS = 3


class CommandClient:
    _LOGGER = logging.getLogger(__name__)

    def __init__(self, user: User):
        self._user = user

        self._device_statuses_updated = False
        self._tcp_manager: TcpManager | None = None

        # Diagnostics counters: how many of each server message we've handled.
        self.status_responses = 0
        self.sync_pushes = 0
        self.device_status_pushes = 0
        self.probe_responses = 0
        self.command_acks = 0
        self.command_nacks = 0
        self.pong_count = 0

        # Hub discovery & routing state:
        # - _status_responsive_hubs: hub device_ids that have answered 0x52 status queries.
        # - _device_hub_map: device_id -> hub device_id that last reported its state.
        # - _poll_hub_index: per-home round-robin cursor for status queries.
        self._status_responsive_hubs: set[int] = set()
        self._device_hub_map: dict[int, int] = {}
        self._poll_hub_index: dict[int, int] = {}

        # In-flight PIPE ACK waiters keyed by (hub_device_id, packet_seq).
        self._pending_acks: dict[tuple[int, int], asyncio.Future] = {}
        self._post_probe_sync_task: asyncio.Task | None = None

    @property
    def probe_completed(self) -> bool:
        """True once at least one device has answered the initial probe."""
        return self._device_statuses_updated

    @property
    def parse_error_count(self) -> int:
        """Count of server packets that failed to parse (from the TCP layer)."""
        return self._tcp_manager.parse_error_count if self._tcp_manager else 0

    @property
    def last_parse_error(self) -> str | None:
        """Message of the most recent packet parse failure, if any."""
        return self._tcp_manager.last_parse_error if self._tcp_manager else None

    @property
    def unhandled_packet_count(self) -> int:
        """Count of inbound packets skipped as unimplemented."""
        return self._tcp_manager.unhandled_packet_count if self._tcp_manager else 0

    @property
    def status_responsive_hubs(self) -> list[int]:
        """Sorted list of hub device IDs that have answered 0x52 status queries."""
        return sorted(self._status_responsive_hubs)

    def seconds_since_last_data(self) -> float:
        """Seconds since any byte arrived from the Cync cloud TCP socket."""
        return self._tcp_manager.seconds_since_last_data() if self._tcp_manager else 0.0

    @property
    def hub_available(self) -> bool:
        """True if any known device can currently act as a Wi-Fi mesh proxy."""
        return any(
            device.wifi_connected and CyncCapability.CAN_ACT_AS_WIFI_PROXY in device.capabilities
            for device in device_storage.get_flattened_devices(self._user.user_id)
        )

    def start_connection(
        self,
        ssl_context: ssl.SSLContext = None,
        ssl_context_no_verify: ssl.SSLContext = None,
    ):
        self._tcp_manager = TcpManager(
            self._user, self.on_message_received, ssl_context, ssl_context_no_verify
        )

    def _schedule_post_probe_sync(self) -> None:
        """After LOGIN + PROBE (including after a socket reconnect), refresh device states."""
        if self._post_probe_sync_task is not None and not self._post_probe_sync_task.done():
            self._post_probe_sync_task.cancel()

        async def _delayed_sync():
            try:
                await asyncio.sleep(2.5)
                await self.update_mesh_devices()
            except asyncio.CancelledError:
                pass
            except Exception as err:  # noqa: BLE001
                self._LOGGER.debug("Post-probe state refresh skipped: %s", err)

        self._post_probe_sync_task = asyncio.create_task(_delayed_sync())

    async def on_message_received(self, parsed_message: ParsedMessage):
        match parsed_message.message_type:
            case MessageType.LOGIN.value:
                self._device_statuses_updated = False
                for dev in device_storage.get_flattened_devices(self._user.user_id):
                    dev.set_wifi_connected(False)
                await self.probe_devices()
                self._schedule_post_probe_sync()

            case MessageType.PROBE.value if parsed_message.version != 0:
                self.probe_responses += 1
                devices_in_home = device_storage.get_associated_home_devices(
                    self._user.user_id, parsed_message.device_id
                )
                device = next(
                    (d for d in devices_in_home if d.device_id == parsed_message.device_id),
                    None,
                )
                if device is not None:
                    device.set_wifi_connected(True)
                    self._device_statuses_updated = True

            case MessageType.SYNC.value:
                self.sync_pushes += 1
                if parsed_message.data:
                    for dev_id in parsed_message.data:
                        self._device_hub_map[dev_id] = parsed_message.device_id
                    await self._send_update_to_listener(parsed_message.data)

            case MessageType.PIPE.value | MessageType.PIPE_SYNC.value:
                # 0x7b / 0x78 command delivery ACK / rejection frame.
                if (
                    parsed_message.is_response
                    and parsed_message.command_code is None
                    and isinstance(parsed_message.data, dict)
                    and "seq" in parsed_message.data
                ):
                    seq = parsed_message.data["seq"]
                    status = parsed_message.data.get("status", 0)
                    if status == 0:
                        self.command_acks += 1
                    else:
                        self.command_nacks += 1
                        self._LOGGER.debug(
                            "Hub %s rejected command seq=%s (status=0x%02x)",
                            parsed_message.device_id,
                            seq,
                            status,
                        )
                    fut = self._pending_acks.pop((parsed_message.device_id, seq), None)
                    if fut is not None and not fut.done():
                        fut.set_result(status)

                elif parsed_message.command_code == PipeCommandCode.QUERY_DEVICE_STATUS_PAGES.value:
                    updated_devices: dict[int, CyncDevice] = parsed_message.data
                    # Each device in a status page already has its own online flag applied by
                    # the parser. Never mark unlisted devices offline: a hub returns at most
                    # ~15 devices per page, only covers its own mesh reach, and other payloads
                    # share command code 0x52.
                    if updated_devices:
                        self.status_responses += 1
                        if parsed_message.device_id is not None:
                            self._status_responsive_hubs.add(parsed_message.device_id)
                        for dev_id in updated_devices:
                            self._device_hub_map[dev_id] = parsed_message.device_id
                        await self._send_update_to_listener(updated_devices)

                elif parsed_message.command_code == PipeCommandCode.DEVICE_STATUS.value:
                    updated_devices = parsed_message.data
                    if updated_devices:
                        self.device_status_pushes += 1
                        for dev_id in updated_devices:
                            self._device_hub_map[dev_id] = parsed_message.device_id
                        await self._send_update_to_listener(updated_devices)

            case MessageType.PING.value:
                self.pong_count += 1

            case MessageType.DISCONNECT.value:
                self._fail_pending_acks()

    def _fail_pending_acks(self) -> None:
        for fut in list(self._pending_acks.values()):
            if not fut.done():
                fut.set_result(-1)
        self._pending_acks.clear()

    def _register_ack_waiters(self, sent: list[tuple[int, int]]) -> list[asyncio.Future]:
        loop = asyncio.get_running_loop()
        futures: list[asyncio.Future] = []
        for key in sent:
            fut = loop.create_future()
            self._pending_acks[key] = fut
            futures.append(fut)
        return futures

    async def wait_for_command_ack(
        self, sent: list[tuple[int, int]], timeout: float = 0.8
    ) -> tuple[bool, bool]:
        """Wait briefly for 0x7b/0x78 delivery ACK(s) for sent (hub_id, seq) pairs.

        Returns (any_accepted, all_rejected). Note that a hub ACK only confirms
        delivery to the hub, not physical execution — state confirmation still
        comes from SYNC / PIPE_SYNC / status pages — but an explicit rejection
        (status != 0) lets the retry engine fail over to another hub immediately.
        """
        if not sent:
            return (False, False)

        futures = [self._pending_acks.get(key) for key in sent]
        futures = [f for f in futures if f is not None]
        if not futures:
            return (False, False)

        try:
            done, pending = await asyncio.wait(
                futures, timeout=timeout, return_when=asyncio.ALL_COMPLETED
            )
        finally:
            for key in sent:
                fut = self._pending_acks.get(key)
                if fut is not None and fut.done():
                    self._pending_acks.pop(key, None)

        results = [f.result() for f in done if not f.cancelled() and f.exception() is None]
        any_accepted = any(r == 0 for r in results)
        all_rejected = len(results) == len(sent) and all(r != 0 for r in results)
        return (any_accepted, all_rejected)

    async def probe_devices(self):
        await self._tcp_manager.probe_devices(
            device_storage.get_flattened_devices(self._user.user_id)
        )

    async def update_mesh_devices(self):
        """Query current device state across each home, discovering responsive hubs."""
        homes_for_user = device_storage.get_user_homes(self._user.user_id)

        hub_devices: list[CyncDevice] = []
        for home in homes_for_user:
            hubs = await self._select_status_hubs(home)
            hub_devices.extend(hubs)

        if hub_devices:
            await self._tcp_manager.update_mesh_devices(hub_devices)

    async def request_device_state(self, controllable: CyncControllable) -> None:
        """Send a targeted mesh state query to verify a specific device's state."""
        associated_home = device_storage.get_home_by_id(
            self._user.user_id, controllable.parent_home_id
        )
        ordered = await self._fetch_ordered_hubs(
            associated_home, target=controllable, probe_wait=HUB_COMMAND_PROBE_WAIT_SECONDS
        )
        query_hubs: list[CyncDevice] = []
        # 1. If the device itself is a Wi-Fi hub, query it directly.
        target_id = getattr(controllable, "device_id", None)
        for hub in ordered:
            if target_id is not None and hub.device_id == target_id:
                query_hubs.append(hub)
                break
        # 2. Also query a known 0x52-responsive hub (or a non-Gen1 hub like a plug/bulb)
        #    so we get a status page even if a Gen1 switch doesn't answer 0x52 itself.
        preferred = self._sort_status_hubs(ordered)
        for hub in preferred:
            if hub not in query_hubs:
                query_hubs.append(hub)
                break
        if not query_hubs and ordered:
            query_hubs.append(ordered[0])

        await self._tcp_manager.update_mesh_devices(query_hubs)

    async def set_power_state(
        self, controllable: CyncControllable, is_on: bool, attempt: int = 1
    ) -> list[tuple[int, int]]:
        """Set device(s) to either on or off via target-first/escalating hubs."""
        associated_home = device_storage.get_home_by_id(
            self._user.user_id, controllable.parent_home_id
        )
        hubs = await self._select_command_hubs(associated_home, controllable, attempt)
        sent: list[tuple[int, int]] = []
        for hub_device in hubs:
            seq = await self._tcp_manager.set_power_state(
                hub_device, controllable.mesh_reference_id, is_on
            )
            sent.append((hub_device.device_id, seq))
        self._register_ack_waiters(sent)
        return sent

    async def set_brightness(
        self, controllable: CyncControllable, brightness: int, attempt: int = 1
    ) -> list[tuple[int, int]]:
        """Sets the brightness. Must be between 0 and 100 inclusive."""
        if brightness < 0 or brightness > 100:
            raise CyncError("Brightness must be between 0 and 100 inclusive")

        associated_home = device_storage.get_home_by_id(
            self._user.user_id, controllable.parent_home_id
        )
        hubs = await self._select_command_hubs(associated_home, controllable, attempt)
        sent: list[tuple[int, int]] = []
        for hub_device in hubs:
            seq = await self._tcp_manager.set_brightness(
                hub_device, controllable.mesh_reference_id, brightness
            )
            sent.append((hub_device.device_id, seq))
        self._register_ack_waiters(sent)
        return sent

    async def set_color_temp(
        self, controllable: CyncControllable, color_temp: int, attempt: int = 1
    ) -> list[tuple[int, int]]:
        """
        Sets the color temperature. Must be between 1 and 100 inclusive.
        1 represents the most "blue" and 100 represents the most "orange".
        """
        if color_temp < 1 or color_temp > 100:
            raise CyncError("Color temperature must be between 1 and 100 inclusive.")

        associated_home = device_storage.get_home_by_id(
            self._user.user_id, controllable.parent_home_id
        )
        hubs = await self._select_command_hubs(associated_home, controllable, attempt)
        sent: list[tuple[int, int]] = []
        for hub_device in hubs:
            seq = await self._tcp_manager.set_color_temp(
                hub_device, controllable.mesh_reference_id, color_temp
            )
            sent.append((hub_device.device_id, seq))
        self._register_ack_waiters(sent)
        return sent

    async def set_rgb(
        self, controllable: CyncControllable, rgb: tuple[int, int, int], attempt: int = 1
    ) -> list[tuple[int, int]]:
        """Sets the RGB color. Each color must be between 0 and 255 inclusive."""
        if rgb[0] > 255 or rgb[1] > 255 or rgb[2] > 255:
            raise CyncError("Each RGB value must be between 0 and 255 inclusive")

        associated_home = device_storage.get_home_by_id(
            self._user.user_id, controllable.parent_home_id
        )
        hubs = await self._select_command_hubs(associated_home, controllable, attempt)
        sent: list[tuple[int, int]] = []
        for hub_device in hubs:
            seq = await self._tcp_manager.set_rgb(
                hub_device, controllable.mesh_reference_id, rgb
            )
            sent.append((hub_device.device_id, seq))
        self._register_ack_waiters(sent)
        return sent

    async def shut_down(self):
        if self._post_probe_sync_task is not None and not self._post_probe_sync_task.done():
            self._post_probe_sync_task.cancel()
        self._fail_pending_acks()
        if self._tcp_manager is not None:
            await self._tcp_manager.shut_down()

    async def _send_update_to_listener(self, updated_data: dict[int, CyncDevice]):
        callback = device_storage.get_user_device_callback(self._user.user_id)
        if callback is not None:
            if asyncio.iscoroutinefunction(callback):
                await callback(updated_data)
            else:
                callback(updated_data)

    def _sort_status_hubs(self, hubs: list[CyncDevice]) -> list[CyncDevice]:
        """Order hubs for 0x52 status queries: known-responsive first, then plugs/lights before Gen1 switches."""
        def _rank(dev: CyncDevice) -> tuple[int, int, int]:
            is_responsive = 0 if dev.device_id in self._status_responsive_hubs else 1
            # SingleChip plugs/bulbs tend to answer 0x52 reliably; Gen1 wall switches sometimes do not.
            is_switch = 1 if DeviceType.is_switch(dev.device_type_id) else 0
            return (is_responsive, is_switch, dev.device_id)

        return sorted(hubs, key=_rank)

    async def _select_status_hubs(self, home: CyncHome) -> list[CyncDevice]:
        """Choose hub(s) to query for periodic status polling in a home."""
        hubs = await self._fetch_ordered_hubs(home, probe_wait=HUB_PROBE_TIMEOUT_SECONDS)
        ranked = self._sort_status_hubs(hubs)
        responsive = [h for h in ranked if h.device_id in self._status_responsive_hubs]

        if responsive:
            if len(responsive) <= 2:
                return responsive
            idx = self._poll_hub_index.get(home.home_id, 0) % len(responsive)
            self._poll_hub_index[home.home_id] = idx + 2
            selected = [responsive[idx], responsive[(idx + 1) % len(responsive)]]
            return selected

        # No hub has answered 0x52 yet: sweep up to 4 hubs per poll (plugs/bulbs first)
        # so we rapidly discover whichever hub(s) answer status pages.
        batch_size = min(4, len(ranked))
        idx = self._poll_hub_index.get(home.home_id, 0) % len(ranked)
        self._poll_hub_index[home.home_id] = idx + batch_size
        return [ranked[(idx + i) % len(ranked)] for i in range(batch_size)]

    async def _select_command_hubs(
        self, home: CyncHome, target: CyncControllable, attempt: int = 1
    ) -> list[CyncDevice]:
        """Choose hub(s) to deliver a command, escalating coverage on retries.

        Attempt 1: if the target itself is a Wi-Fi hub, send directly to it (zero BLE hops,
                   no mesh congestion). Otherwise send via its last-seen/primary hub + 1 backup.
        Attempt 2: target/primary hub + a secondary hub (both direct Wi-Fi and BLE mesh relay).
        Attempt 3+: target/primary hub + rotating additional hubs across the home.
        """
        ordered = await self._fetch_ordered_hubs(
            home, target=target, probe_wait=HUB_COMMAND_PROBE_WAIT_SECONDS
        )
        target_id = getattr(target, "device_id", None)
        target_is_first = target_id is not None and ordered[0].device_id == target_id

        if attempt <= 1:
            selected = [ordered[0]] if target_is_first else ordered[:2]
        elif attempt == 2:
            selected = ordered[:2]
        elif attempt == 3:
            if len(ordered) <= 3:
                selected = ordered[:]
            else:
                selected = [ordered[0], ordered[2], ordered[3]]
        else:
            # Final escalation: primary + rotating slice of up to 4 other hubs.
            others = ordered[1:]
            if len(others) <= 4:
                selected = ordered[:]
            else:
                offset = ((attempt - 4) * 3) % len(others)
                rotated = [others[(offset + i) % len(others)] for i in range(4)]
                selected = [ordered[0], *rotated]

        self._LOGGER.debug(
            "Command attempt %d for %s via hub(s): %s",
            attempt,
            target.name,
            [h.name for h in selected],
        )
        return selected

    async def _fetch_ordered_hubs(
        self,
        home: CyncHome,
        target: CyncControllable | None = None,
        probe_wait: float = HUB_PROBE_TIMEOUT_SECONDS,
    ) -> list[CyncDevice]:
        """Return all eligible hubs in a home ordered best-first for the target."""
        deadline = time.monotonic() + probe_wait
        while not self._device_statuses_updated and time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            self._LOGGER.debug("Awaiting probe initialization before fetching hub.")

        proxies = [
            device
            for device in home.get_flattened_device_list()
            if CyncCapability.CAN_ACT_AS_WIFI_PROXY in device.capabilities
        ]
        connected = [d for d in proxies if d.wifi_connected]
        if not connected:
            # Probes still pending or none answered yet: fall back to cloud-reported online proxies.
            connected = [d for d in proxies if d.is_online]
            if connected:
                self._LOGGER.debug(
                    "Using %d cloud-online proxy device(s) while probes are pending",
                    len(connected),
                )
        if not connected:
            raise NoHubConnectedError(
                "No Wi-Fi-connected device in this home can act as a mesh proxy."
            )

        target_id = getattr(target, "device_id", None) if target is not None else None
        last_hub_id = self._device_hub_map.get(target_id) if target_id is not None else None

        def _priority(dev: CyncDevice) -> tuple[int, int, int, int]:
            is_self = 0 if (target_id is not None and dev.device_id == target_id) else 1
            is_last_hub = 0 if (last_hub_id is not None and dev.device_id == last_hub_id) else 1
            is_responsive = 0 if dev.device_id in self._status_responsive_hubs else 1
            return (is_self, is_last_hub, is_responsive, dev.device_id)

        return sorted(connected, key=_priority)

    async def _fetch_hub_device(self, home: CyncHome) -> CyncDevice:
        """Fetch a single eligible hub device from a home (backwards-compatible helper)."""
        return (await self._fetch_ordered_hubs(home))[0]
