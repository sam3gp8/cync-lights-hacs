"""Module responsible for parsing raw TCP packets received from the Cync server into a more usable format."""

from __future__ import annotations
from typing import TYPE_CHECKING

import logging
import struct

from ..devices import device_storage
from ..devices.device_types import DeviceType
from .packet import (
    ParsedMessage,
    ParsedInnerFrame,
    MessageType,
    PipeCommandCode,
    PipeDirection,
    generate_checksum,
)
from ..devices.capabilities import DEVICE_CAPABILITIES, CyncCapability

if TYPE_CHECKING:
    from ..devices import CyncDevice

_LOGGER = logging.getLogger(__name__)

_CONTROL_COMMAND_CODES = {
    PipeCommandCode.SET_POWER_STATE.value,
    PipeCommandCode.SET_BRIGHTNESS.value,
    PipeCommandCode.SET_COLOR.value,
    PipeCommandCode.COMBO_CONTROL.value,
}


def parse_packet(packet: bytearray | bytes, user_id: int) -> ParsedMessage:
    packet_type = (packet[0] & 0xF0) >> 4
    is_response = bool((packet[0] & 0x08) >> 3)
    version = packet[0] & 0x7
    packet_length = struct.unpack(">I", packet[1:5])[0]
    packet = packet[5:]

    if len(packet) != packet_length:
        raise ValueError(
            "Provided packet length did not match actual packet length. Expected: {}, got: {}".format(
                packet_length, len(packet)
            )
        )

    match packet_type:
        case MessageType.LOGIN.value:
            return ParsedMessage(MessageType.LOGIN.value, is_response, None, None, version)
        case MessageType.PROBE.value:
            return _parse_probe_packet(packet, is_response, version)
        case MessageType.SYNC.value:
            return _parse_sync_packet(packet, is_response, version, user_id)
        case MessageType.PIPE.value:
            return _parse_pipe_packet(packet, packet_length, is_response, version, user_id)
        case MessageType.PIPE_SYNC.value:
            return _parse_pipe_sync_packet(packet, packet_length, is_response, version, user_id)
        case MessageType.PING.value:
            return ParsedMessage(MessageType.PING.value, is_response, None, None, version)
        case MessageType.DISCONNECT.value:
            reason = packet[0] if packet else 0
            return ParsedMessage(MessageType.DISCONNECT.value, is_response, user_id, reason, version)
        case _:
            raise NotImplementedError


def _apply_device_state(
    resolved_devices: list[CyncDevice],
    is_on: bool,
    brightness: int,
    color_mode: int,
    rgb: tuple[int, int, int],
    is_online: bool | None = None,
) -> dict[int, CyncDevice]:
    """Apply parsed state bytes to every resolved controllable device (light, switch, plug, fan)."""
    updated: dict[int, CyncDevice] = {}
    for device in resolved_devices:
        if DeviceType.is_light(device.device_type_id):
            device.update_state(is_on, brightness, color_mode, rgb, is_online)
            updated[device.device_id] = device
        elif DeviceType.is_switch(device.device_type_id) or DeviceType.is_fan(device.device_type_id):
            device.update_state(is_on, brightness, is_online)
            updated[device.device_id] = device
        elif DeviceType.is_plug(device.device_type_id):
            device.update_state(is_on, is_online)
            updated[device.device_id] = device
        elif device.supports_capability(CyncCapability.ON_OFF):
            device.update_state(is_on, brightness, is_online)
            updated[device.device_id] = device
    return updated


def _parse_probe_packet(packet: bytearray | bytes, is_response, version) -> ParsedMessage:
    device_id = struct.unpack(">I", packet[0:4])[0]
    data = packet[4:]

    return ParsedMessage(MessageType.PROBE.value, is_response, device_id, data, version)


def _parse_sync_packet(packet: bytearray | bytes, is_response, version, user_id) -> ParsedMessage:
    if len(packet) < 7:
        raise NotImplementedError
    device_id = struct.unpack(">I", packet[0:4])[0]
    device_list = device_storage.get_associated_home_devices(user_id, device_id)
    device_type = next(
        (device.device_type_id for device in device_list if device.device_id == device_id),
        None,
    )
    if device_type is None:
        raise NotImplementedError
    is_mesh_device = CyncCapability.NO_MESH not in DEVICE_CAPABILITIES.get(device_type, set())

    updated_device_data: dict[int, CyncDevice] = {}

    if packet[4:7].hex() == "010106" and is_mesh_device:
        remaining = packet[7:]
        # Each entry is a 1-byte marker, a 2-byte length (lower 12 bits), and that many
        # bytes of device state. A hub packs multiple devices in one packet after rapid
        # or group changes.
        while len(remaining) > 3:
            info_length = struct.unpack(">H", remaining[1:3])[0] & 0x0FFF
            if info_length == 0:
                break
            entry = remaining[3:info_length + 3]
            remaining = remaining[info_length + 3:]
            if len(entry) < 7:
                break
            mesh_id = entry[0]
            resolved_devices = [
                device for device in device_list if device.isolated_mesh_id == mesh_id
            ]
            if not resolved_devices:
                # A mesh id we can't map to a known cloud device (e.g. a device
                # removed from the account but still physically in the mesh) must
                # not abort the whole packet - that would drop every other
                # device's update and leave them stuck "unavailable".
                _LOGGER.debug("Skipping SYNC state for unknown mesh ID %s", mesh_id)
                continue

            updated_device_data.update(
                _apply_device_state(
                    resolved_devices,
                    is_on=bool(entry[1]),
                    brightness=entry[2],
                    color_mode=entry[3],
                    rgb=(entry[4], entry[5], entry[6]),
                    is_online=True,
                )
            )

        return ParsedMessage(MessageType.SYNC.value, is_response, device_id, updated_device_data, version)

    _LOGGER.debug(
        "Ignoring unrecognized SYNC packet from device %s (prefix=%s, len=%d)",
        device_id,
        packet[4:7].hex(),
        len(packet),
    )
    raise NotImplementedError


def _parse_pipe_packet(packet: bytearray | bytes, length, is_response, version, user_id) -> ParsedMessage:
    if length < 4:
        raise NotImplementedError
    device_id = struct.unpack(">I", packet[0:4])[0]

    # 0x7b / 0x78 command ACK / rejection: [device_id:4][seq:2][status:1]
    if is_response and length == 7:
        seq = struct.unpack(">H", packet[4:6])[0]
        status = packet[6]
        return ParsedMessage(
            MessageType.PIPE.value,
            True,
            device_id,
            {"seq": seq, "status": status},
            version,
            command_code=None,
        )

    device_list = device_storage.get_associated_home_devices(user_id, device_id)

    if length > 7 and packet[7] == 0x7e:
        inner_frame = _parse_inner_packet_frame(packet[7:], device_list)
    else:
        raise NotImplementedError

    return ParsedMessage(
        MessageType.PIPE.value,
        is_response,
        device_id,
        inner_frame.data,
        version,
        inner_frame.command_type,
    )


def _parse_pipe_sync_packet(packet: bytearray | bytes, length, is_response, version, user_id) -> ParsedMessage:
    """Parse a PIPE_SYNC (0x83) packet pushed by a hub on state change or status query reply.

    In practice, Cync's cloud delivers both per-device state pushes (0xdb DEVICE_STATUS —
    e.g. right after a command or physical switch flip) and paginated mesh status replies
    (0x52 QUERY_DEVICE_STATUS_PAGES) inside PIPE_SYNC frames with the exact same inner
    0x7e...0x7e framing as PIPE (0x73).
    """
    if length < 4:
        raise NotImplementedError
    device_id = struct.unpack(">I", packet[0:4])[0]
    device_list = device_storage.get_associated_home_devices(user_id, device_id)

    if length > 7 and packet[7] == 0x7e:
        inner_frame = _parse_inner_packet_frame(packet[7:], device_list)
    else:
        raise NotImplementedError

    return ParsedMessage(
        MessageType.PIPE_SYNC.value,
        is_response,
        device_id,
        inner_frame.data,
        version,
        inner_frame.command_type,
    )


def _parse_inner_packet_frame(frame_bytes: bytearray | bytes, device_list) -> ParsedInnerFrame:
    if len(frame_bytes) < 10 or frame_bytes[0] != 0x7e or frame_bytes[-1] != 0x7e:
        raise ValueError("Invalid delimiters for inner packet frame")

    frame_bytes = frame_bytes[1:-1]  # Trim off delimiters
    frame_bytes = _decode_7e_usages(frame_bytes)

    if len(frame_bytes) < 10:
        raise ValueError("Inner packet frame too short")

    frame_bytes = frame_bytes[4:]  # Trim off sequence number, we don't need it

    direction = frame_bytes[0]
    command_code = frame_bytes[1]
    data_length = struct.unpack("<H", frame_bytes[2:4])[0]

    frame_checksum = frame_bytes[-1]
    if not _does_checksum_match(frame_bytes[1:-1], frame_checksum):
        raise ValueError("Invalid checksum for inner packet frame")

    if 4 + data_length > len(frame_bytes) - 1:
        raise ValueError("Inner packet data length exceeds frame size")

    payload = frame_bytes[4:4 + data_length]

    match command_code:
        case PipeCommandCode.QUERY_DEVICE_STATUS_PAGES.value:
            parsed_data = _parse_device_status_pages_command(payload, device_list)
        case PipeCommandCode.DEVICE_STATUS.value:
            parsed_data = _parse_device_status_command(payload, device_list)
        case _ if direction == PipeDirection.RESPONSE.value and command_code in _CONTROL_COMMAND_CODES:
            parsed_data = {"ack": True, "ok": (len(payload) == 0 or payload[0] == 1)}
        case _:
            raise NotImplementedError

    return ParsedInnerFrame(command_code, parsed_data)


def _parse_device_status_pages_command(data_bytes: bytearray | bytes, device_list) -> dict[int, CyncDevice]:
    updated_device_data: dict[int, CyncDevice] = {}
    if len(data_bytes) < 6:
        return updated_device_data

    device_count = struct.unpack("<H", data_bytes[4:6])[0]
    trimmed_bytes = data_bytes[6:]
    # Other payloads share command code 0x52 (e.g. 20-byte non-page frames where
    # bytes 4-5 read as 65280). A real page carries 24 bytes per device entry.
    if len(trimmed_bytes) < device_count * 24:
        return updated_device_data

    for _ in range(device_count):
        device_data = trimmed_bytes[0:24]
        trimmed_bytes = trimmed_bytes[24:]

        mesh_id = struct.unpack("<H", device_data[0:2])[0]
        is_online = device_data[3]
        is_on = device_data[8]
        brightness = device_data[12]
        color_mode = device_data[16]
        rgb = (device_data[20], device_data[21], device_data[22])

        resolved_devices = [
            device for device in device_list if device.isolated_mesh_id == mesh_id
        ]
        if not resolved_devices:
            # A mesh id we can't map to a known cloud device (e.g. a device
            # removed from the account but still physically in the mesh, or a
            # group/scene entry). Skip it rather than raising, which would
            # discard the entire status page and leave every other device stuck
            # at its last state - the root cause of "all lights unavailable"
            # even though the cloud connection is healthy.
            continue

        updated_device_data.update(
            _apply_device_state(
                resolved_devices,
                is_on=bool(is_on),
                brightness=brightness,
                color_mode=color_mode,
                rgb=rgb,
                is_online=bool(is_online),
            )
        )

    return updated_device_data


def _parse_device_status_command(data_bytes: bytearray | bytes, device_list) -> dict[int, CyncDevice]:
    """Parse a per-device state push carried under PipeCommandCode.DEVICE_STATUS (0xdb).

    Observed layout (19 bytes):
      [0]     counter
      [1:3]   header marker (typically 22 11)
      [3:5]   mesh ID (little-endian uint16)
      [5:7]   mesh ID repeated (little-endian uint16)
      [7:10]  db 11 02
      [10]    recently_seen / online flag (1 = active/online)
      [11]    power state (0 = off, non-zero = on)
      [12]    brightness (0-100)
      [13]    color mode / temperature
      [14:17] RGB
      [17:19] trailing bytes (typically 00 00)

    Other non-state payloads share command code 0xdb (e.g. 22 33 ... ea 11 ...);
    anything that does not carry the db 11 02 signature is ignored cleanly.
    """
    updated_device_data: dict[int, CyncDevice] = {}
    if len(data_bytes) < 17 or data_bytes[7:10] != b"\xdb\x11\x02":
        return updated_device_data

    # Resolve mesh ID from bytes [5:7], falling back to [3:5] and 8-bit [5].
    candidate_ids = [
        struct.unpack("<H", data_bytes[5:7])[0],
        struct.unpack("<H", data_bytes[3:5])[0],
        data_bytes[5],
    ]
    resolved_devices: list[CyncDevice] = []
    for mesh_id in candidate_ids:
        resolved_devices = [
            device for device in device_list if device.isolated_mesh_id == mesh_id
        ]
        if resolved_devices:
            break

    if not resolved_devices:
        _LOGGER.debug("Skipping DEVICE_STATUS for unknown mesh IDs %s", candidate_ids)
        return updated_device_data

    recently_seen = data_bytes[10]
    is_on = bool(data_bytes[11])
    brightness = data_bytes[12]
    color_mode = data_bytes[13]
    rgb = (data_bytes[14], data_bytes[15], data_bytes[16])
    # Mark online when the hub confirms the device was recently seen; do not
    # spuriously mark offline from a single distant hub's stale cache.
    online_update = True if recently_seen else None

    updated_device_data.update(
        _apply_device_state(
            resolved_devices,
            is_on=is_on,
            brightness=brightness,
            color_mode=color_mode,
            rgb=rgb,
            is_online=online_update,
        )
    )
    return updated_device_data


def _decode_7e_usages(frame_bytes: bytearray | bytes) -> bytearray | bytes:
    """
    When sending inner frames, the byte 0x7e is encoded as 0x7d5e if it's within the inner frame,
    so it isn't mistaken for a frame boundary marker.
    We need to undo that when reading it.
    """
    return frame_bytes.replace(b"\x7d\x5e", b"\x7e")


def _does_checksum_match(data_bytes: bytearray | bytes, expected_checksum: int) -> bool:
    if not data_bytes:
        return False
    checksum_result = generate_checksum(data_bytes)
    return checksum_result == expected_checksum
