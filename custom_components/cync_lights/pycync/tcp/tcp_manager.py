"""
This TCP manager is responsible for maintaining the open TCP connection against the Cync server, and sending/receiving
packets associated with device events.
"""

from __future__ import annotations

from asyncio import CancelledError
try:
    from asyncio import QueueShutDown
except ImportError:
    class QueueShutDown(Exception):
        pass
from typing import TYPE_CHECKING

import asyncio
import logging
import socket
import ssl
import struct
import time
from typing import Callable

from .. import User
from . import packet_builder, packet_parser
from .packet import MessageType

if TYPE_CHECKING:
    from ..devices import CyncDevice

TCP_API_HOSTNAME = "cm-sec.gelighting.com"
TCP_API_TLS_PORT = 23779
_CONNECTION_LOST_STRING = "CyncConnectionLost"

_HEARTBEAT_INTERVAL_SECONDS = 20
_HEARTBEAT_TIMEOUT_SECONDS = 90
_RECONNECT_DELAY_SECONDS = 10
_SEND_READY_TIMEOUT_SECONDS = 15
_MAX_PACKET_LENGTH = 65536


class TcpManager:
    _LOGGER = logging.getLogger(__name__)

    def __init__(
        self,
        user: User,
        client_callback: Callable,
        ssl_context: ssl.SSLContext = None,
        ssl_context_no_verify: ssl.SSLContext = None,
    ):
        self._user = user

        self._packet_queue: asyncio.Queue | None = None
        self._client_callback = client_callback

        self._ssl_context = ssl_context
        self._ssl_context_no_verify = ssl_context_no_verify

        self._login_acknowledged = False
        self._shutting_down = False

        # Diagnostics: how many inbound packets failed to parse, and the most
        # recent error. A non-zero count while devices are unavailable means
        # the cloud IS answering but its reply can't be decoded - a protocol
        # gap to chase, not a stale session.
        self.parse_error_count = 0
        self.last_parse_error: str | None = None
        self.unhandled_packet_count = 0

        self._process_packet_task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._reconnect_task: asyncio.Task | None = None
        self._transport: asyncio.Transport | None = None
        self._protocol: CyncTcpProtocol | None = None

        self._tcp_client_startup = asyncio.create_task(self._start_tcp_client())

    def seconds_since_last_data(self) -> float:
        """Seconds since any byte arrived from the Cync TCP server."""
        if self._protocol is None:
            return 0.0
        return self._protocol.seconds_since_last_data()

    @staticmethod
    def _enable_tcp_keepalive(transport: asyncio.Transport | None) -> None:
        """Enable OS-level TCP keepalive so silent NAT/Wi-Fi drops surface quickly."""
        if transport is None:
            return
        sock = transport.get_extra_info("socket")
        if sock is None:
            return
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 15)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except OSError:
            pass

    async def _start_tcp_client(self, delay_seconds: int | None = None):
        connected = False

        if delay_seconds:
            await asyncio.sleep(delay_seconds)

        while not connected and not self._shutting_down:
            try:
                await self._establish_tcp_connection()
            except asyncio.CancelledError:
                return
            except Exception as err:  # noqa: BLE001
                self._LOGGER.error(
                    "Failed to connect to Cync server (%s). Retrying in 5 seconds...",
                    err,
                )
                await asyncio.sleep(5)
            else:
                if self._shutting_down:
                    if self._transport is not None:
                        self._transport.close()
                    return
                connected = True
                self._enable_tcp_keepalive(self._transport)

                self._process_packet_task = asyncio.create_task(
                    self._process_packets(), name="Process Cync Packets"
                )
                self._heartbeat_task = asyncio.create_task(
                    self._send_pings(), name="Send Heartbeats"
                )

                self._process_packet_task.add_done_callback(self._read_task_finished)
                self._heartbeat_task.add_done_callback(self._heartbeat_finished)

    def _note_parse_error(self, message: str) -> None:
        """Record an inbound-packet parse failure for diagnostics."""
        self.parse_error_count += 1
        self.last_parse_error = message

    def _note_unhandled_packet(self) -> None:
        """Record an unimplemented packet type for diagnostics."""
        self.unhandled_packet_count += 1

    def _schedule_reconnect(self, delay_seconds: int = _RECONNECT_DELAY_SECONDS) -> None:
        if self._shutting_down:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(
            self._start_tcp_client(delay_seconds), name="Reconnect to Cync"
        )

    async def _establish_tcp_connection(self):
        if self._ssl_context is None:
            context = ssl.create_default_context()
        else:
            context = self._ssl_context

        self._packet_queue = asyncio.Queue()

        def protocol_factory():
            return CyncTcpProtocol(
                self._packet_queue,
                self._user,
                self._note_parse_error,
                self._note_unhandled_packet,
            )

        try:
            self._transport, self._protocol = await asyncio.get_running_loop().create_connection(
                protocol_factory,
                host=TCP_API_HOSTNAME,
                port=TCP_API_TLS_PORT,
                ssl=context,
            )
        except Exception:
            # Normally this isn't something you'd want to do.
            # However, Cync's server has a 2+ year expired certificate and the common name doesn't match.
            # Why they haven't renewed/fixed it, and why their devices allow this, who knows...
            self._LOGGER.debug(
                "Could not connect to Cync TCP server with strict TLS. Using relaxed TLS."
            )

            if self._ssl_context_no_verify is None:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            else:
                context = self._ssl_context_no_verify

            self._transport, self._protocol = await asyncio.get_running_loop().create_connection(
                protocol_factory,
                host=TCP_API_HOSTNAME,
                port=TCP_API_TLS_PORT,
                ssl=context,
            )

    async def _process_packets(self):
        """Process parsed packets as they're added to the async queue."""

        while True:
            try:
                parsed_packet = await self._packet_queue.get()
            except QueueShutDown:
                self._LOGGER.debug("Shutting down queue")
                break

            if parsed_packet == _CONNECTION_LOST_STRING:
                self._login_acknowledged = False
                if not self._shutting_down:
                    self._LOGGER.error(
                        "Cync server connection closed. Reconnecting in %d seconds...",
                        _RECONNECT_DELAY_SECONDS,
                    )
                    self._schedule_reconnect(_RECONNECT_DELAY_SECONDS)
                break
            else:
                match parsed_packet.message_type:
                    case MessageType.LOGIN.value:
                        self._login_acknowledged = True
                    case MessageType.DISCONNECT.value:
                        self._login_acknowledged = False
                        await self._client_callback(parsed_packet)
                        raise ConnectionClosedError

                await self._client_callback(parsed_packet)

    def _read_task_finished(self, future):
        if self._packet_queue is not None:
            try:
                self._packet_queue.shutdown()
            except AttributeError:
                pass
        if self._transport is not None:
            self._transport.close()

        self._login_acknowledged = False
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()

        try:
            future.result()
        except CancelledError:
            self._LOGGER.info("Cync client shutting down")
        except Exception as err:  # noqa: BLE001
            if not self._shutting_down:
                self._LOGGER.error(
                    "Cync server connection closed (%s). Reconnecting in %d seconds...",
                    err,
                    _RECONNECT_DELAY_SECONDS,
                )
                self._schedule_reconnect(_RECONNECT_DELAY_SECONDS)

    def _heartbeat_finished(self, future):
        if future.cancelled() or self._shutting_down:
            return
        exc = future.exception()
        if exc is not None:
            self._LOGGER.error("Cync heartbeat failed, dropping connection: %s", exc)
            if self._transport is not None:
                self._transport.abort()

    async def _send_request(self, request: bytes) -> None:
        deadline = time.monotonic() + _SEND_READY_TIMEOUT_SECONDS
        while not self._login_acknowledged or self._transport is None or self._transport.is_closing():
            if self._shutting_down:
                raise ConnectionClosedError("Cync TCP client is shutting down")
            if time.monotonic() >= deadline:
                raise ConnectionClosedError("Timed out awaiting Cync TCP login acknowledge")
            await asyncio.sleep(0.25)
            self._LOGGER.debug("Awaiting login acknowledge before sending request.")
        self._transport.write(request)

    async def _send_pings(self):
        """Periodically send a ping to the Cync server and abort if the socket goes completely silent."""

        while not self._shutting_down:
            await asyncio.sleep(_HEARTBEAT_INTERVAL_SECONDS)
            if self._shutting_down:
                return

            silent_for = self.seconds_since_last_data()
            if silent_for > _HEARTBEAT_TIMEOUT_SECONDS:
                self._LOGGER.warning(
                    "No data from Cync server in %.0fs — aborting socket to reconnect",
                    silent_for,
                )
                if self._transport is not None:
                    self._transport.abort()
                return

            if (
                self._login_acknowledged
                and self._transport is not None
                and not self._transport.is_closing()
            ):
                self._transport.write(bytes.fromhex("d300000000"))

    async def probe_devices(self, devices: list[CyncDevice]):
        """Probe all account devices to see which ones are responsive over Wi-Fi."""

        for device in devices:
            probe_device_packet = packet_builder.build_probe_request_packet(device.device_id)
            await self._send_request(probe_device_packet)

    async def shut_down(self):
        """Shut down the Cync client connection cleanly without hanging."""

        self._shutting_down = True
        for task in (self._tcp_client_startup, self._reconnect_task, self._heartbeat_task):
            if task is not None and not task.done():
                task.cancel()

        if (
            self._login_acknowledged
            and self._transport is not None
            and not self._transport.is_closing()
        ):
            try:
                self._transport.write(bytes.fromhex("e30000000103"))
            except Exception:  # noqa: BLE001
                pass

        if self._process_packet_task is not None and not self._process_packet_task.done():
            self._process_packet_task.cancel()
        if self._transport is not None:
            self._transport.close()

    async def update_mesh_devices(self, hub_devices: list[CyncDevice]):
        """Get new device state."""
        for hub_device in hub_devices:
            state_request_packet = packet_builder.build_state_query_request_packet(hub_device.device_id)
            await self._send_request(state_request_packet)

    async def set_power_state(self, hub_device: CyncDevice, mesh_id: int, is_on: bool) -> int:
        """Set device(s) to either on or off; returns the 16-bit outer packet counter."""
        request_packet = packet_builder.build_power_state_request_packet(
            hub_device.device_id, mesh_id, is_on
        )
        await self._send_request(request_packet)
        return struct.unpack(">H", request_packet[9:11])[0]

    async def set_brightness(self, hub_device: CyncDevice, mesh_id: int, brightness: int) -> int:
        """Sets the brightness; returns the 16-bit outer packet counter."""
        request_packet = packet_builder.build_brightness_request_packet(
            hub_device.device_id, mesh_id, brightness
        )
        await self._send_request(request_packet)
        return struct.unpack(">H", request_packet[9:11])[0]

    async def set_color_temp(self, hub_device: CyncDevice, mesh_id: int, color_temp: int) -> int:
        """Sets the color temperature; returns the 16-bit outer packet counter."""
        request_packet = packet_builder.build_color_temp_request_packet(
            hub_device.device_id, mesh_id, color_temp
        )
        await self._send_request(request_packet)
        return struct.unpack(">H", request_packet[9:11])[0]

    async def set_rgb(self, hub_device: CyncDevice, mesh_id: int, rgb: tuple[int, int, int]) -> int:
        """Sets the RGB color; returns the 16-bit outer packet counter."""
        request_packet = packet_builder.build_rgb_request_packet(
            hub_device.device_id, mesh_id, rgb
        )
        await self._send_request(request_packet)
        return struct.unpack(">H", request_packet[9:11])[0]


class CyncTcpProtocol(asyncio.Protocol):
    """Protocol class for framing and processing the Cync TCP byte stream."""

    _LOGGER = logging.getLogger(__name__)

    def __init__(
        self,
        packet_queue: asyncio.Queue,
        user,
        on_parse_error: Callable | None = None,
        on_unhandled_packet: Callable | None = None,
    ):
        self._transport = None
        self._packet_queue = packet_queue
        self._user = user
        self._on_parse_error = on_parse_error
        self._on_unhandled_packet = on_unhandled_packet
        self._buffer = bytearray()
        self._last_data_time: float | None = None

    def seconds_since_last_data(self) -> float:
        """Seconds since any byte arrived (or since connection opened)."""
        if self._last_data_time is None:
            return 0.0
        return time.monotonic() - self._last_data_time

    def connection_made(self, transport):
        self._transport = transport
        self._buffer.clear()
        self._last_data_time = time.monotonic()

        self._log_in()

    def connection_lost(self, exc):
        try:
            self._packet_queue.put_nowait(_CONNECTION_LOST_STRING)
        except QueueShutDown:
            self._LOGGER.debug("Queue already shut down.")

    def data_received(self, data):
        self._last_data_time = time.monotonic()
        self._buffer.extend(data)

        while len(self._buffer) >= 5:
            packet_length = struct.unpack(">I", self._buffer[1:5])[0]
            if packet_length > _MAX_PACKET_LENGTH:
                self._LOGGER.error(
                    "Corrupt Cync packet length %d (header=0x%02x); resetting stream buffer",
                    packet_length,
                    self._buffer[0],
                )
                if self._on_parse_error is not None:
                    self._on_parse_error(f"CorruptPacketLength: {packet_length}")
                self._buffer.clear()
                break

            total_length = 5 + packet_length
            if len(self._buffer) < total_length:
                # Wait for remaining TCP bytes to complete this packet.
                break

            packet = bytes(self._buffer[:total_length])
            del self._buffer[:total_length]
            try:
                parsed_packet = packet_parser.parse_packet(packet, self._user.user_id)
                self._packet_queue.put_nowait(parsed_packet)
            except NotImplementedError:
                self._LOGGER.debug(
                    "Ignoring unimplemented Cync packet type=0x%02x len=%d",
                    packet[0],
                    packet_length,
                )
                if self._on_unhandled_packet is not None:
                    self._on_unhandled_packet()
            except Exception as ex:  # noqa: BLE001
                self._LOGGER.error("Unhandled exception while parsing packet: %s", ex)
                if self._on_parse_error is not None:
                    self._on_parse_error(f"{type(ex).__name__}: {ex}")

    def _log_in(self):
        login_request_packet = packet_builder.build_login_request_packet(
            self._user.authorize, self._user.user_id
        )
        self._transport.write(login_request_packet)


class ConnectionClosedError(Exception):
    """Connection closed error"""
