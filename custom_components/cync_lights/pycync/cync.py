"""
The main API interface for the Cync library.
Each instance of this class corresponds to one user, and all devices/homes associated with that user.
"""

import asyncio
import logging
import ssl
from typing import Callable

from .auth import Auth
from .devices import create_device, CyncDevice, device_storage
from .exceptions import MissingAuthError
from .const import REST_API_BASE_URL
from .devices.groups import CyncRoom, CyncGroup, CyncHome
from .tcp.command_client import CommandClient


_LOGGER = logging.getLogger(__name__)


class Cync:
    def __init__(self, auth: Auth):
        """
        Initialize a Cync object.
        The static create function should be used to create a new Cync object.
        """
        if not auth.user:
            raise MissingAuthError("No logged in user exists on auth object.")
        self._auth = auth
        self._command_client = CommandClient(auth.user)
        # Outcome of the most recent mesh state query, for diagnostics. The
        # query runs detached, so this is the only place its result is visible
        # without turning on debug logging.
        self._last_state_query_error: str | None = None

    @classmethod
    async def create(cls, auth: Auth, ssl_context: ssl.SSLContext = None, ssl_context_no_verify: ssl.SSLContext = None):
        cync_api = Cync(auth)

        await cync_api.refresh_home_info()
        cync_api._command_client.start_connection(ssl_context, ssl_context_no_verify)

        return cync_api

    def get_logged_in_user(self):
        """Get logged in user."""

        return self._auth.user

    async def refresh_credentials(self):
        """Refresh user credentials."""
        await self._auth.async_refresh_user_token()
        return self.get_logged_in_user()

    def set_update_callback(self, update_callback: Callable):
        """
        Set the callback function that will be called when a device's state changes,
        or when a poll request for device state receives a response.
        """
        device_storage.set_user_device_callback(self._auth.user.user_id, update_callback)

    def update_device_states(self):
        """Query the server for current device states, and update the devices."""
        task = asyncio.create_task(self._command_client.update_mesh_devices())
        task.add_done_callback(self._log_state_query_result)

    async def request_device_state(self, controllable) -> None:
        """Request fresh state from the hub(s) for a specific device."""
        await self._command_client.request_device_state(controllable)

    def seconds_since_last_data(self) -> float:
        """Seconds since any byte arrived from the Cync cloud TCP connection."""
        return self._command_client.seconds_since_last_data()

    def _log_state_query_result(self, task: "asyncio.Task") -> None:
        """Surface failures from the fire-and-forget mesh-state query.

        The query runs as a detached task, so without this its exceptions
        (e.g. NoHubConnectedError, or a timeout waiting on the mesh reply) are
        swallowed - the caller never learns the state refresh failed, and
        devices silently stay "unavailable". Record and log it so the failure
        is visible both in the log and in the diagnostics download.
        """
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception as err:  # noqa: BLE001 - detached task, log everything
            self._last_state_query_error = f"{type(err).__name__}: {err}"
            _LOGGER.warning("Failed to refresh Cync device states", exc_info=True)
        else:
            self._last_state_query_error = None

    def diagnostics(self) -> dict:
        """Return a snapshot of mesh-query health for the diagnostics download."""
        cc = self._command_client
        return {
            "probe_completed": cc.probe_completed,
            "hub_available": cc.hub_available,
            "last_state_query_error": self._last_state_query_error,
            "probe_responses": cc.probe_responses,
            "status_responses": cc.status_responses,
            "sync_pushes": cc.sync_pushes,
            "device_status_pushes": cc.device_status_pushes,
            "command_acks": cc.command_acks,
            "command_nacks": cc.command_nacks,
            "pong_count": cc.pong_count,
            "last_server_data_s_ago": round(cc.seconds_since_last_data(), 1),
            "status_responsive_hubs": cc.status_responsive_hubs,
            "unhandled_packet_count": cc.unhandled_packet_count,
            "parse_error_count": cc.parse_error_count,
            "last_parse_error": cc.last_parse_error,
        }

    def get_devices(self):
        """Get a flat list of devices associated with this user."""
        return device_storage.get_flattened_devices(self._auth.user.user_id)

    def get_homes(self):
        """Get all homes, devices, and groups for the account."""
        return device_storage.get_user_homes(self._auth.user.user_id)

    async def refresh_home_info(self):
        """Refresh all nested home information for this account, and update the device storage."""
        device_info = await self._auth._send_user_request(
            f"{REST_API_BASE_URL}/v2/user/{self._auth.user.user_id}/subscribe/devices")
        home_entries = [device for device in device_info if device.get("source") == 5]
        homes = []

        for home_json in home_entries:
            _pid = home_json.get("product_id")
            _hid = home_json.get("id")
            home_devices: list[CyncDevice] = []
            rooms: list[CyncRoom] = []
            groups: list[CyncGroup] = []
            home: CyncHome = CyncHome(home_json["name"], _hid, [], [])
            mesh_device_info = await self._auth._send_user_request(
                f"{REST_API_BASE_URL}/v2/product/{_pid}/device/{_hid}/property")
            mesh_devices = [mesh_device for mesh_device in mesh_device_info.get("bulbsArray", []) if
                            "switchID" in mesh_device]
            for mesh_device in mesh_devices:
                matching_device = next((device for device in device_info if device["id"] == mesh_device["switchID"]),
                                       None)
                if matching_device is not None:
                    created_device = create_device(matching_device, mesh_device, home.home_id, self._command_client)

                    home_devices.append(created_device)

            room_json = []
            group_json = []
            if "groupsArray" in mesh_device_info:
                room_json = [group for group in mesh_device_info["groupsArray"] if group.get("isSubgroup") == False]
                group_json = [group for group in mesh_device_info["groupsArray"] if group.get("isSubgroup") == True]

            for group in group_json:
                group_devices = [device for device in home_devices if
                                 device.isolated_mesh_id in group.get("deviceIDArray", [])]
                groups.append(
                    CyncGroup(group["displayName"], group["groupID"], home.home_id, group_devices,
                              self._command_client))
                home_devices = [device for device in home_devices if device not in group_devices]

            for room in room_json:
                room_devices = [device for device in home_devices if
                                device.isolated_mesh_id in room.get("deviceIDArray", [])]
                room_groups = [group for group in groups if group.group_id in room.get("subgroupIDArray", [])]
                rooms.append(CyncRoom(room["displayName"], room["groupID"], home.home_id, room_groups, room_devices,
                                      self._command_client))
                home_devices = [device for device in home_devices if device not in room_devices]

            home.global_devices = home_devices
            home.rooms = rooms
            homes.append(home)

        device_storage.set_user_homes(self._auth.user.user_id, homes)

    async def shut_down(self):
        """Shut down the command client instance and close its associated connections."""
        await self._command_client.shut_down()
