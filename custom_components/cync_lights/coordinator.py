"""DataUpdateCoordinator for the Cync Lights integration.

Manages the pycync cloud connection, authentication/token refresh, and
keeps a live device-state cache that platform entities read from.

Note on connection health: pycync reconnects its own TCP socket when it
drops, but it does not re-sync device state afterwards. Devices whose
`is_online` flag flipped to False during the outage stay False forever,
which surfaces in Home Assistant as permanently "unavailable" entities.
This coordinator therefore polls actively and rebuilds the whole
connection if the cloud stops pushing state altogether.
"""
from __future__ import annotations

import asyncio
import logging
import ssl
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_USERNAME, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    DEFAULT_SCAN_INTERVAL,
    STALE_PUSH_SECONDS,
    SERVER_SILENCE_SECONDS,
    TOKEN_REFRESH_MARGIN,
    COMMAND_MAX_ATTEMPTS,
    COMMAND_INLINE_ATTEMPTS,
    COMMAND_CONFIRM_TIMEOUT,
    COMMAND_QUERY_DELAY,
    COMMAND_ECHO_GRACE_SECONDS,
    COMMAND_MISMATCH_RETRY_DELAY,
    PLUG_TYPE_IDS,
    FAN_TYPE_IDS,
    CONF_ASSUME_AVAILABLE,
    CONF_ENABLE_LOCAL,
    CONF_HOST_IP,
    CONF_MANAGE_ADGUARD,
    CONF_ADGUARD_URL,
    CONF_ADGUARD_USERNAME,
    CONF_ADGUARD_PASSWORD,
    CONF_ENABLE_DNS,
    CONF_DNS_UPSTREAM,
    DEFAULT_DNS_UPSTREAM,
    CYNC_DEVICE_HOST,
    LOCAL_SERVER_PORT,
)
from .pycync.auth import Auth, AuthFailedError
from .pycync.cync import Cync
from .pycync.user import User
from .pycync.devices.devices import CyncFan, CyncLight
from .pycync.devices.capabilities import CyncCapability
from .adguard import AdGuardClient, AdGuardError
from .cert import ensure_certificate
from .local_server import CyncLocalServer
from .dns_server import CyncDnsServer

_LOGGER = logging.getLogger(__name__)


def _make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    except ssl.SSLError:
        pass
    return ctx


_SSL_CONTEXT = _make_ssl_context()


def _read_device_state(
    pdev: Any,
    supports_brightness: bool,
    supports_rgb: bool,
    is_fan: bool = False,
) -> tuple[bool, bool, int, tuple[int, int, int] | None]:
    """Safely extract (online, power, brightness, rgb) from any pycync device."""
    new_online = bool(getattr(pdev, "is_online", False))

    if hasattr(pdev, "is_on") and pdev.supports_capability(CyncCapability.ON_OFF):
        new_on = bool(pdev.is_on)
    else:
        new_on = bool(getattr(pdev, "_is_on", False))

    if (supports_brightness or is_fan or isinstance(pdev, CyncFan)) and hasattr(
        pdev, "brightness"
    ):
        try:
            new_bri = int(pdev.brightness)
        except Exception:  # noqa: BLE001
            new_bri = int(getattr(pdev, "_brightness", 0))
    else:
        new_bri = 0

    new_rgb: tuple[int, int, int] | None = None
    if supports_rgb and hasattr(pdev, "rgb"):
        try:
            new_rgb = tuple(pdev.rgb)
        except Exception:  # noqa: BLE001
            new_rgb = None

    return new_online, new_on, new_bri, new_rgb


@dataclass
class CyncDeviceState:
    """Lightweight, HA-facing snapshot of one Cync device's state."""

    pycync_dev: Any
    switch_id: int
    name: str
    device_type: int
    is_plug: bool = False
    is_fan: bool = False
    supports_brightness: bool = False
    supports_color_temp: bool = False
    supports_rgb: bool = False
    online: bool = False
    power: bool = False
    brightness: int = 0
    color_temp_kelvin: int = 0
    rgb: tuple[int, int, int] = (255, 255, 255)
    # Hardware-confirmed state from actual cloud/local packets (distinct from UI cache).
    confirmed_power: Optional[bool] = None
    confirmed_brightness: Optional[int] = None
    last_confirmed_at: float = 0.0
    # Diagnostics: monotonic timestamps of the last state change and the last
    # time this device was reported online.
    last_change: float = 0.0
    last_online: float = 0.0


@dataclass
class _PendingCommand:
    """Tracks an in-flight command awaiting hardware state verification."""

    generation: int
    desired_power: bool
    desired_brightness: Optional[int] = None
    sent_at: float = 0.0
    confirmed_event: asyncio.Event = field(default_factory=asyncio.Event)
    mismatch_event: asyncio.Event = field(default_factory=asyncio.Event)
    saw_mismatch: bool = False
    confirmed: bool = False
    last_reported_power: Optional[bool] = None
    last_reported_brightness: Optional[int] = None

    def matches(self, power: bool, brightness: int, check_brightness: bool) -> bool:
        if power != self.desired_power:
            return False
        if (
            check_brightness
            and self.desired_power
            and self.desired_brightness is not None
        ):
            return abs(brightness - self.desired_brightness) <= 2
        return True


class CyncCoordinator(DataUpdateCoordinator[dict[int, CyncDeviceState]]):
    """Coordinates the pycync cloud connection for one Cync account."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.entry = entry
        self.username: str = entry.data[CONF_USERNAME]
        self.password: str = entry.data[CONF_PASSWORD]

        self._cync: Optional[Cync] = None
        self._auth: Optional[Auth] = None
        self.devices: dict[int, CyncDeviceState] = {}

        # Per-device command verification & retry state.
        self._cmd_gen: dict[int, int] = {}
        self._pending_cmds: dict[int, _PendingCommand] = {}
        self._retry_tasks: dict[int, asyncio.Task] = {}
        self._ever_received_state_push: bool = False
        self._cmd_stats: dict[str, int] = {
            "sent": 0,
            "confirmed_first_try": 0,
            "confirmed_after_retry": 0,
            "failed": 0,
        }

        # Monotonic timestamp of the last state push received from the cloud/local.
        self._last_push: float = time.monotonic()
        self._reconnecting = False
        # Diagnostics counters.
        self._reconnect_count: int = 0
        self._connected_at: float = 0.0
        self._last_reconnect_at: float = 0.0

        # Local control (optional).
        self._local_server: Optional[CyncLocalServer] = None
        self._dns_server: Optional[CyncDnsServer] = None
        self._adguard: Optional[AdGuardClient] = None
        # switch_id -> hub switch_id that owns the local connection,
        # populated as devices connect to the local server.
        self._local_hub_for: dict[int, int] = {}

    @property
    def local_enabled(self) -> bool:
        return bool(self.entry.options.get(CONF_ENABLE_LOCAL))

    @property
    def assume_available(self) -> bool:
        """When set, keep entities available while the cloud connection is up."""
        return bool(self.entry.options.get(CONF_ASSUME_AVAILABLE))

    # -- Connection lifecycle ------------------------------------------------

    async def async_connect(self) -> None:
        """Authenticate (using the stored token if possible) and connect."""
        session = async_get_clientsession(self.hass)
        auth = Auth(session, username=self.username, password=self.password)

        data = self.entry.data
        restored = False
        user = None
        try:
            user = User(
                data["access_token"],
                data.get("refresh_token", ""),
                data["authorize"],
                int(data["user_id"]),
                expires_at=data.get("expires_at") or (time.time() + 604800),
            )
            auth._user = user  # noqa: SLF001 - restoring a saved session
            restored = True
            _LOGGER.debug("Restored saved Cync session for user_id=%s", user.user_id)
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.info("No usable saved token (%s) - logging in fresh", err)

        if not restored:
            try:
                user = await auth.login()
            except AuthFailedError as err:
                raise ConfigEntryAuthFailed(
                    f"Cync authentication failed: {err}"
                ) from err
            self._async_persist_token(user)
            _LOGGER.info("Authenticated with Cync as %s", self.username)

        self._auth = auth

        try:
            self._cync = await Cync.create(
                auth, ssl_context=_SSL_CONTEXT, ssl_context_no_verify=_SSL_CONTEXT
            )
        except AuthFailedError as err:
            if restored:
                _LOGGER.info("Saved Cync token rejected - retrying fresh login")
                try:
                    user = await auth.login()
                except AuthFailedError as login_err:
                    raise ConfigEntryAuthFailed(
                        f"Cync credentials no longer valid: {login_err}"
                    ) from login_err
                self._async_persist_token(user)
                try:
                    self._cync = await Cync.create(
                        auth,
                        ssl_context=_SSL_CONTEXT,
                        ssl_context_no_verify=_SSL_CONTEXT,
                    )
                except Exception as err2:  # noqa: BLE001
                    raise UpdateFailed(
                        f"Could not connect to Cync cloud: {err2}"
                    ) from err2
            else:
                raise ConfigEntryAuthFailed(
                    f"Cync authentication failed: {err}"
                ) from err
        except Exception as err:
            raise UpdateFailed(f"Could not connect to Cync cloud: {err}") from err

        self._cync.set_update_callback(self._handle_state_update)
        _LOGGER.debug("Connected to Cync cloud; waiting for device probe")

        # pycync probes devices right after login; capabilities and state are
        # not reliably populated until that finishes.
        await asyncio.sleep(5)

        self._load_devices()
        self._last_push = time.monotonic()
        self._connected_at = time.monotonic()
        self._request_states()

        _LOGGER.info(
            "Cync connected - %d device(s) loaded (%d online)",
            len(self.devices),
            sum(1 for d in self.devices.values() if d.online),
        )

        # Optionally bring up the local-control path.
        if self.local_enabled:
            await self._async_start_local()

    async def _async_start_local(self) -> None:
        """Start the local TLS server and set the AdGuard rewrite if enabled."""
        opts = self.entry.options
        host_ip = opts.get(CONF_HOST_IP)

        cert_path = self.hass.config.path("cync_local_server.crt")
        key_path = self.hass.config.path("cync_local_server.key")
        if not await self.hass.async_add_executor_job(
            ensure_certificate, cert_path, key_path
        ):
            _LOGGER.error("Local control enabled but certificate generation failed")
            return

        if self._local_server is None:
            self._local_server = CyncLocalServer(
                cert_file=cert_path,
                key_file=key_path,
                port=LOCAL_SERVER_PORT,
                state_callback=self._handle_local_state,
            )
            try:
                await self._local_server.start()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Could not start local Cync server: %s", err)
                self._local_server = None
                return

        if opts.get(CONF_ENABLE_DNS) and host_ip and self._dns_server is not None:
            pass
        elif opts.get(CONF_ENABLE_DNS) and host_ip:
            self._dns_server = CyncDnsServer(
                host_ip=host_ip,
                answer_ip=host_ip,
                hostnames=[CYNC_DEVICE_HOST, "cm-sec.gelighting.com", "cm-ge.xlink.cn"],
                upstream=opts.get(CONF_DNS_UPSTREAM) or DEFAULT_DNS_UPSTREAM,
            )
            try:
                await self._dns_server.start()
                _LOGGER.info(
                    "Built-in DNS server active. Set your router/DHCP to hand out "
                    "%s as the DNS server for your Cync devices so they resolve "
                    "%s to Home Assistant.",
                    host_ip,
                    CYNC_DEVICE_HOST,
                )
            except Exception as err:  # noqa: BLE001 - never break cloud on a bind failure
                _LOGGER.error(
                    "Could not start built-in DNS server on %s:53 (%s). Port 53 may "
                    "be in use; use AdGuard/another DNS to point %s at %s instead.",
                    host_ip, err, CYNC_DEVICE_HOST, host_ip,
                )
                self._dns_server = None
        elif opts.get(CONF_MANAGE_ADGUARD) and opts.get(CONF_ADGUARD_URL) and host_ip:
            session = async_get_clientsession(self.hass)
            self._adguard = AdGuardClient(
                session,
                opts[CONF_ADGUARD_URL],
                opts.get(CONF_ADGUARD_USERNAME, ""),
                opts.get(CONF_ADGUARD_PASSWORD, ""),
            )
            try:
                await self._adguard.async_set_cync_rewrite(host_ip)
            except AdGuardError as err:
                _LOGGER.error("Could not set AdGuard rewrite: %s", err)
        elif self.local_enabled:
            _LOGGER.info(
                "Local server running on :%d. Point %s at %s in your DNS for "
                "devices to connect locally.",
                LOCAL_SERVER_PORT,
                CYNC_DEVICE_HOST,
                host_ip or "this host",
            )

    def _handle_local_state(
        self,
        mesh_id: int,
        is_on: bool,
        brightness: int,
        color_temp: int,
        r: int,
        g: int,
        b: int,
        hub_id: Optional[int] = None,
        is_online: bool = True,
    ) -> None:
        """State update coming from a directly-connected local device."""
        st = self._device_for_mesh_id(mesh_id)
        if st is None:
            self._last_push = time.monotonic()
            return
        if hub_id is not None:
            self._local_hub_for[st.switch_id] = hub_id

        rgb = (r, g, b) if st.supports_rgb else None
        if self._apply_hardware_report(st, is_online, is_on, brightness, rgb):
            self.async_set_updated_data(self.devices)

    async def _async_reconnect(self) -> None:
        """Tear down and rebuild the cloud connection."""
        if self._reconnecting:
            return
        self._reconnecting = True
        try:
            self._reconnect_count += 1
            self._last_reconnect_at = time.monotonic()
            _LOGGER.warning(
                "Rebuilding Cync cloud connection (reconnect #%d)",
                self._reconnect_count,
            )
            if self._cync is not None:
                try:
                    await self._cync.shut_down()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Error shutting down old Cync connection: %s", err)
                self._cync = None

            await self.async_connect()
            _LOGGER.info("Cync connection re-established")
        finally:
            self._reconnecting = False

    async def async_shutdown_connection(self) -> None:
        # Cancel any background command verification/retry tasks first.
        for task in list(self._retry_tasks.values()):
            if not task.done():
                task.cancel()
        self._retry_tasks.clear()
        for pending in list(self._pending_cmds.values()):
            pending.confirmed_event.set()
        self._pending_cmds.clear()

        if self._adguard is not None:
            try:
                await self._adguard.async_clear_cync_rewrite()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error clearing AdGuard rewrite: %s", err)
            self._adguard = None
        if self._dns_server is not None:
            try:
                await self._dns_server.stop()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error stopping built-in DNS server: %s", err)
            self._dns_server = None
        if self._local_server is not None:
            try:
                await self._local_server.stop()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error stopping local server: %s", err)
            self._local_server = None
        if self._cync:
            try:
                await self._cync.shut_down()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error during Cync shutdown: %s", err)

    def local_command_target(self, switch_id: int) -> Optional[tuple[int, int]]:
        """If a device is reachable via the local server, return (hub_id, mesh_id)."""
        if self._local_server is None:
            return None
        connected = set(self._local_server.connected_device_ids)
        if not connected:
            return None
        st = self.devices.get(switch_id)
        mesh_ref = (
            getattr(st.pycync_dev, "mesh_reference_id", None) if st is not None else None
        )
        if mesh_ref is None:
            return None
        if switch_id in connected:
            return (switch_id, mesh_ref)
        hub = self._local_hub_for.get(switch_id)
        if hub is not None and hub in connected:
            return (hub, mesh_ref)
        return (sorted(connected)[0], mesh_ref)

    def _local_command_targets(self, switch_id: int, attempt: int) -> list[tuple[int, int]]:
        """Return ordered local (hub_id, mesh_id) target(s) for a command attempt."""
        primary = self.local_command_target(switch_id)
        if primary is None or self._local_server is None:
            return []
        if attempt <= 1:
            return [primary]
        mesh_ref = primary[1]
        others = [
            (cid, mesh_ref)
            for cid in sorted(self._local_server.connected_device_ids)
            if cid != primary[0]
        ]
        if attempt == 2:
            return [primary, *others[:1]]
        return [primary, *others[:3]]

    def _device_for_mesh_id(self, mesh_id: int) -> Optional[CyncDeviceState]:
        """Map a per-home mesh id from a local PIPE record to our device."""
        for cand in self.devices.values():
            if getattr(cand.pycync_dev, "mesh_reference_id", None) == mesh_id:
                return cand
        st = self.devices.get(mesh_id)
        if st is not None:
            return st
        for cand in self.devices.values():
            if cand.switch_id == mesh_id:
                return cand
        return None

    @property
    def local_server(self) -> Optional[CyncLocalServer]:
        return self._local_server

    # -- Verified command execution with automatic retries -------------------

    async def async_send_command(
        self,
        switch_id: int,
        desired_power: bool,
        *,
        brightness: Optional[int] = None,
        color_temp_pct: Optional[int] = None,
        rgb: Optional[tuple[int, int, int]] = None,
        is_fan_speed: bool = False,
    ) -> bool:
        """Send a command to a device, verify hardware state, and retry until confirmed.

        Awaits up to COMMAND_INLINE_ATTEMPTS inline (returning immediately —
        typically in <1s — as soon as hardware confirms the state). If still
        unconfirmed, continues retrying in a tracked background task up to
        COMMAND_MAX_ATTEMPTS. A newer command for the same device supersedes
        any in-flight retry cleanly.
        """
        st = self.devices.get(switch_id)
        if st is None:
            return False

        # Supersede any prior in-flight command or background retry for this device.
        gen = self._cmd_gen.get(switch_id, 0) + 1
        self._cmd_gen[switch_id] = gen
        old_task = self._retry_tasks.pop(switch_id, None)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        old_pending = self._pending_cmds.pop(switch_id, None)
        if old_pending is not None:
            old_pending.confirmed_event.set()

        pending = _PendingCommand(
            generation=gen,
            desired_power=desired_power,
            desired_brightness=brightness,
        )
        self._pending_cmds[switch_id] = pending
        self._cmd_stats["sent"] += 1

        any_hub_acked = False
        for attempt in range(1, COMMAND_INLINE_ATTEMPTS + 1):
            if self._cmd_gen.get(switch_id) != gen:
                return False

            confirmed, hub_acked = await self._async_run_command_attempt(
                st,
                pending,
                attempt=attempt,
                desired_power=desired_power,
                brightness=brightness,
                color_temp_pct=color_temp_pct,
                rgb=rgb,
                is_fan_speed=is_fan_speed,
            )
            any_hub_acked = any_hub_acked or hub_acked
            if self._cmd_gen.get(switch_id) != gen:
                return False
            if confirmed:
                self._record_command_confirmed(st, attempt)
                return True

            # No-op command safeguard: if the device was ALREADY confirmed in the
            # desired state, the hub ACKed delivery on >=2 attempts without any
            # mismatch, and this account's hubs don't answer 0x52 queries, the
            # device simply had no state transition to broadcast.
            if self._is_verified_noop(st, pending, attempt, any_hub_acked, brightness):
                self._pending_cmds.pop(switch_id, None)
                self._record_command_confirmed(st, attempt)
                return True

        # Inline attempts exhausted without confirmation.
        # Compatibility fallback for explicit assume_available when no pushes ever flow.
        if (
            self.assume_available
            and not self._ever_received_state_push
            and any_hub_acked
            and not pending.saw_mismatch
        ):
            self._pending_cmds.pop(switch_id, None)
            st.power = desired_power
            if brightness is not None and (st.supports_brightness or is_fan_speed):
                st.brightness = brightness
            if rgb is not None and st.supports_rgb:
                st.rgb = rgb
            self.async_set_updated_data(self.devices)
            _LOGGER.debug(
                "Accepted %s -> %s optimistically (assume_available enabled, no state pushes on account)",
                st.name,
                "on" if desired_power else "off",
            )
            return True

        # Reconcile HA to actual reported hardware state if we saw a mismatch
        # (never lie to HA that a light is off when hardware says it's still on).
        if pending.saw_mismatch and pending.last_reported_power is not None:
            st.power = pending.last_reported_power
            if pending.last_reported_brightness is not None and (
                st.supports_brightness or st.is_fan
            ):
                st.brightness = pending.last_reported_brightness
            self.async_set_updated_data(self.devices)

        if COMMAND_MAX_ATTEMPTS > COMMAND_INLINE_ATTEMPTS:
            _LOGGER.warning(
                "%s did not confirm %s after %d attempt(s) (reported=%s); "
                "continuing retries in background",
                st.name,
                "on" if desired_power else "off",
                COMMAND_INLINE_ATTEMPTS,
                pending.last_reported_power,
            )
            task = asyncio.create_task(
                self._async_background_retries(
                    st,
                    pending,
                    gen=gen,
                    start_attempt=COMMAND_INLINE_ATTEMPTS + 1,
                    desired_power=desired_power,
                    brightness=brightness,
                    color_temp_pct=color_temp_pct,
                    rgb=rgb,
                    is_fan_speed=is_fan_speed,
                    any_hub_acked=any_hub_acked,
                ),
                name=f"cync_retry_{switch_id}_{gen}",
            )
            self._retry_tasks[switch_id] = task
        else:
            self._finalize_failed_command(st, pending, gen, desired_power)

        return False

    async def _async_background_retries(
        self,
        st: CyncDeviceState,
        pending: _PendingCommand,
        *,
        gen: int,
        start_attempt: int,
        desired_power: bool,
        brightness: Optional[int],
        color_temp_pct: Optional[int],
        rgb: Optional[tuple[int, int, int]],
        is_fan_speed: bool,
        any_hub_acked: bool,
    ) -> None:
        try:
            for attempt in range(start_attempt, COMMAND_MAX_ATTEMPTS + 1):
                if self._cmd_gen.get(st.switch_id) != gen:
                    return
                confirmed, hub_acked = await self._async_run_command_attempt(
                    st,
                    pending,
                    attempt=attempt,
                    desired_power=desired_power,
                    brightness=brightness,
                    color_temp_pct=color_temp_pct,
                    rgb=rgb,
                    is_fan_speed=is_fan_speed,
                )
                any_hub_acked = any_hub_acked or hub_acked
                if self._cmd_gen.get(st.switch_id) != gen:
                    return
                if confirmed:
                    self._record_command_confirmed(st, attempt)
                    return
                if self._is_verified_noop(st, pending, attempt, any_hub_acked, brightness):
                    self._pending_cmds.pop(st.switch_id, None)
                    self._record_command_confirmed(st, attempt)
                    return

            self._finalize_failed_command(st, pending, gen, desired_power)
        except asyncio.CancelledError:
            pass
        finally:
            if self._retry_tasks.get(st.switch_id) is asyncio.current_task():
                self._retry_tasks.pop(st.switch_id, None)

    def _is_verified_noop(
        self,
        st: CyncDeviceState,
        pending: _PendingCommand,
        attempt: int,
        any_hub_acked: bool,
        brightness: Optional[int],
    ) -> bool:
        if attempt < 2 or not any_hub_acked or pending.saw_mismatch:
            return False
        if st.confirmed_power != pending.desired_power:
            return False
        if brightness is not None and (st.supports_brightness or st.is_fan):
            if st.confirmed_brightness is None or abs(st.confirmed_brightness - brightness) > 2:
                return False
        # Only use no-op completion if 0x52 status queries aren't answering on this account.
        if self._cync is not None and self._cync.diagnostics().get("status_responses", 0) > 0:
            return False
        return True

    def _record_command_confirmed(self, st: CyncDeviceState, attempt: int) -> None:
        if attempt == 1:
            self._cmd_stats["confirmed_first_try"] += 1
        else:
            self._cmd_stats["confirmed_after_retry"] += 1
            _LOGGER.info(
                "Cync command for %s confirmed on retry attempt %d (power=%s)",
                st.name,
                attempt,
                st.power,
            )
        self.async_set_updated_data(self.devices)

    def _finalize_failed_command(
        self,
        st: CyncDeviceState,
        pending: _PendingCommand,
        gen: int,
        desired_power: bool,
    ) -> None:
        if self._cmd_gen.get(st.switch_id) != gen:
            return
        if self._pending_cmds.get(st.switch_id) is pending:
            self._pending_cmds.pop(st.switch_id, None)
        self._cmd_stats["failed"] += 1
        if st.confirmed_power is not None:
            st.power = st.confirmed_power
        if st.confirmed_brightness is not None and (st.supports_brightness or st.is_fan):
            st.brightness = st.confirmed_brightness
        self.async_set_updated_data(self.devices)
        _LOGGER.error(
            "Failed to verify %s reached %s after %d attempts (last confirmed power=%s)",
            st.name,
            "on" if desired_power else "off",
            COMMAND_MAX_ATTEMPTS,
            st.confirmed_power,
        )

    async def _async_dispatch_command(
        self,
        st: CyncDeviceState,
        desired_power: bool,
        *,
        brightness: Optional[int],
        color_temp_pct: Optional[int],
        rgb: Optional[tuple[int, int, int]],
        is_fan_speed: bool,
        attempt: int,
    ) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
        """Send one attempt of a command via local server and/or cloud.

        Returns (cloud_sent_acks, local_targets_used).
        """
        pd = st.pycync_dev
        command_client = getattr(pd, "_command_client", None)
        srv = self._local_server
        local_targets = self._local_command_targets(st.switch_id, attempt)

        if local_targets and srv is not None:
            for hub_id, mesh_id in local_targets:
                if desired_power:
                    if brightness is not None and (st.supports_brightness or is_fan_speed):
                        if not st.power or attempt > 1:
                            srv.set_power(hub_id, mesh_id, True)
                        srv.set_brightness(hub_id, mesh_id, brightness)
                    else:
                        srv.set_power(hub_id, mesh_id, True)
                    if color_temp_pct is not None and st.supports_color_temp:
                        srv.set_color_temp(hub_id, mesh_id, color_temp_pct)
                    if rgb is not None and st.supports_rgb:
                        srv.set_rgb(hub_id, mesh_id, rgb[0], rgb[1], rgb[2])
                else:
                    srv.set_power(hub_id, mesh_id, False)

        # Use cloud path when not locally connected, or as fallback on attempt >= 3.
        cloud_sent: list[tuple[int, int]] = []
        use_cloud = (not local_targets or attempt >= 3) and command_client is not None
        if use_cloud:
            try:
                if desired_power:
                    if brightness is not None and (st.supports_brightness or is_fan_speed):
                        if not st.power or attempt > 1:
                            cloud_sent.extend(
                                await command_client.set_power_state(pd, True, attempt=attempt)
                            )
                        cloud_sent.extend(
                            await command_client.set_brightness(pd, brightness, attempt=attempt)
                        )
                    else:
                        cloud_sent.extend(
                            await command_client.set_power_state(pd, True, attempt=attempt)
                        )
                    if color_temp_pct is not None and st.supports_color_temp:
                        cloud_sent.extend(
                            await command_client.set_color_temp(pd, color_temp_pct, attempt=attempt)
                        )
                    if rgb is not None and st.supports_rgb:
                        cloud_sent.extend(
                            await command_client.set_rgb(pd, rgb, attempt=attempt)
                        )
                else:
                    cloud_sent.extend(
                        await command_client.set_power_state(pd, False, attempt=attempt)
                    )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Error sending Cync command for %s (attempt %d): %s",
                    st.name,
                    attempt,
                    err,
                )

        return cloud_sent, local_targets

    async def _async_request_targeted_verification(
        self, st: CyncDeviceState, local_targets: list[tuple[int, int]], attempt: int
    ) -> None:
        """Actively poll the device/hub to verify state if no push arrived yet."""
        if local_targets and self._local_server is not None:
            if attempt >= 2:
                self._local_server.query_all()
            else:
                self._local_server.query_state(local_targets[0][0])
        if self._cync is not None and (not local_targets or attempt >= 2):
            try:
                await self._cync.request_device_state(st.pycync_dev)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Targeted state query failed for %s: %s", st.name, err)

    async def _async_run_command_attempt(
        self,
        st: CyncDeviceState,
        pending: _PendingCommand,
        *,
        attempt: int,
        desired_power: bool,
        brightness: Optional[int],
        color_temp_pct: Optional[int],
        rgb: Optional[tuple[int, int, int]],
        is_fan_speed: bool,
    ) -> tuple[bool, bool]:
        """Execute one send -> wait -> active-query -> confirm cycle.

        Returns (confirmed, any_hub_acked).
        """
        pending.sent_at = time.monotonic()
        pending.mismatch_event.clear()
        pending.saw_mismatch = False

        cloud_sent, local_targets = await self._async_dispatch_command(
            st,
            desired_power,
            brightness=brightness,
            color_temp_pct=color_temp_pct,
            rgb=rgb,
            is_fan_speed=is_fan_speed,
            attempt=attempt,
        )

        # Phase A: Wait up to COMMAND_QUERY_DELAY for an immediate state push or hub NACK.
        any_hub_acked = False
        all_rejected = False
        cc = getattr(st.pycync_dev, "_command_client", None)
        nack_event = asyncio.Event()

        async def _watch_acks() -> None:
            nonlocal any_hub_acked, all_rejected
            if not (cloud_sent and cc is not None and hasattr(cc, "wait_for_command_ack")):
                return
            try:
                any_hub_acked, all_rejected = await cc.wait_for_command_ack(
                    cloud_sent, timeout=COMMAND_QUERY_DELAY
                )
                if all_rejected:
                    nack_event.set()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                pass

        ack_task = asyncio.create_task(_watch_acks())
        wait_tasks: list[asyncio.Task] = [
            asyncio.create_task(pending.confirmed_event.wait()),
            asyncio.create_task(pending.mismatch_event.wait()),
            asyncio.create_task(nack_event.wait()),
        ]
        try:
            _, still_pending = await asyncio.wait(
                wait_tasks,
                timeout=COMMAND_QUERY_DELAY,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in still_pending:
                t.cancel()
            await asyncio.gather(*wait_tasks, return_exceptions=True)
        finally:
            if not ack_task.done():
                ack_task.cancel()
            await asyncio.gather(ack_task, return_exceptions=True)

        if self._cmd_gen.get(st.switch_id) != pending.generation:
            return (False, any_hub_acked)
        if pending.confirmed:
            return (True, any_hub_acked)
        if all_rejected:
            _LOGGER.debug(
                "All target hub(s) rejected command for %s on attempt %d — escalating",
                st.name,
                attempt,
            )
            await asyncio.sleep(COMMAND_MISMATCH_RETRY_DELAY)
            return (False, any_hub_acked)
        if pending.saw_mismatch:
            _LOGGER.debug(
                "%s reported mismatching state (%s != %s) on attempt %d — retrying",
                st.name,
                pending.last_reported_power,
                desired_power,
                attempt,
            )
            await asyncio.sleep(COMMAND_MISMATCH_RETRY_DELAY)
            return (False, any_hub_acked)

        # Phase B: No push arrived yet — actively query the hub/device and wait the remainder.
        await self._async_request_targeted_verification(st, local_targets, attempt)

        if self._cmd_gen.get(st.switch_id) != pending.generation:
            return (False, any_hub_acked)

        remaining_wait = max(0.5, COMMAND_CONFIRM_TIMEOUT - COMMAND_QUERY_DELAY)
        if attempt >= 3:
            remaining_wait += 0.5

        wait_tasks_b = [
            asyncio.create_task(pending.confirmed_event.wait()),
            asyncio.create_task(pending.mismatch_event.wait()),
        ]
        try:
            _, still_pending_b = await asyncio.wait(
                wait_tasks_b,
                timeout=remaining_wait,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in still_pending_b:
                t.cancel()
            await asyncio.gather(*wait_tasks_b, return_exceptions=True)
        finally:
            for t in wait_tasks_b:
                if not t.done():
                    t.cancel()

        if self._cmd_gen.get(st.switch_id) != pending.generation:
            return (False, any_hub_acked)
        if pending.confirmed:
            return (True, any_hub_acked)
        if pending.saw_mismatch:
            await asyncio.sleep(COMMAND_MISMATCH_RETRY_DELAY)

        return (False, any_hub_acked)

    # -- Periodic update -----------------------------------------------------

    async def _async_update_data(self) -> dict[int, CyncDeviceState]:
        """Poll: refresh the token if needed, check socket liveness, and poll state."""
        await self._async_maybe_refresh_token()

        if self._cync is None:
            await self._async_reconnect()
            return self.devices

        now = time.monotonic()
        diag = self._cync.diagnostics()
        server_silent_for = self._cync.seconds_since_last_data()
        connected_for = now - self._connected_at if self._connected_at else 0.0
        push_silent_for = now - self._last_push

        if server_silent_for > SERVER_SILENCE_SECONDS:
            _LOGGER.warning(
                "No bytes received from Cync server in %.0fs - rebuilding connection",
                server_silent_for,
            )
            await self._async_reconnect()
        elif diag.get("probe_responses", 0) == 0 and connected_for > 30:
            _LOGGER.warning(
                "No probe responses received %.0fs after connect - rebuilding connection",
                connected_for,
            )
            await self._async_reconnect()
        elif diag.get("status_responses", 0) > 0 and push_silent_for > STALE_PUSH_SECONDS:
            _LOGGER.warning(
                "Status polling stopped answering for %.0fs - rebuilding connection",
                push_silent_for,
            )
            await self._async_reconnect()
        else:
            _LOGGER.debug(
                "Requesting Cync state refresh (last push %.0fs ago, server data %.0fs ago)",
                push_silent_for,
                server_silent_for,
            )
            self._request_states()

        return self.devices

    def _request_states(self) -> None:
        """Ask the cloud for a fresh state snapshot of all devices."""
        if self._cync is None:
            return
        try:
            self._cync.update_device_states()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Failed to request Cync device states: %s", err)

    async def _async_maybe_refresh_token(self) -> None:
        """Refresh the access token when it is close to expiring."""
        if self._cync is None or self._auth is None:
            return
        user = self._auth.user
        if user is None:
            return
        if user.expires_at - time.time() > TOKEN_REFRESH_MARGIN:
            return

        try:
            refreshed = await self._cync.refresh_credentials()
        except AuthFailedError as err:
            raise ConfigEntryAuthFailed(
                f"Cync token refresh rejected: {err}"
            ) from err
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Cync token refresh failed: %s", err)
            return

        _LOGGER.info("Refreshed Cync access token")
        self._async_persist_token(refreshed or user)

    def _async_persist_token(self, user: User) -> None:
        """Save the current token back into the config entry."""
        new_data = {
            **self.entry.data,
            "access_token": user.access_token,
            "refresh_token": user.refresh_token,
            "authorize": user.authorize,
            "user_id": user.user_id,
            "expires_at": user.expires_at,
        }
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    # -- Device cache --------------------------------------------------------

    def _load_devices(self) -> None:
        """Build the HA-facing device cache from pycync's device list.

        Existing CyncDeviceState objects are updated in place where possible so
        that entities holding a reference keep working across a reconnect, and
        known power/brightness state is preserved until a fresh live packet arrives.
        """
        pycync_devices = self._cync.get_devices()
        seen: set[int] = set()

        for pd in pycync_devices:
            supports_bri = pd.supports_capability(CyncCapability.DIMMING)
            supports_ct = pd.supports_capability(CyncCapability.CCT_COLOR)
            supports_rgb = pd.supports_capability(CyncCapability.RGB_COLOR)

            is_fan = pd.device_type_id in FAN_TYPE_IDS
            is_plug = pd.device_type_id in PLUG_TYPE_IDS and not is_fan

            pd_online, pd_on, pd_bri, pd_rgb = _read_device_state(
                pd, supports_bri, supports_rgb, is_fan
            )

            existing = self.devices.get(pd.device_id)
            if existing is not None:
                existing.pycync_dev = pd
                existing.name = pd.name
                existing.online = pd_online
                if getattr(pd, "state_known", False):
                    existing.power = pd_on
                    existing.brightness = pd_bri
                    if pd_rgb is not None and supports_rgb:
                        existing.rgb = pd_rgb
                else:
                    # Seed newly constructed device with last known state so
                    # reconnects don't wipe lights/switches back to False.
                    pd._is_on = existing.power  # noqa: SLF001
                    pd._brightness = existing.brightness  # noqa: SLF001
            else:
                self.devices[pd.device_id] = CyncDeviceState(
                    pycync_dev=pd,
                    switch_id=pd.device_id,
                    name=pd.name,
                    device_type=pd.device_type_id,
                    is_plug=is_plug,
                    is_fan=is_fan,
                    supports_brightness=supports_bri,
                    supports_color_temp=supports_ct,
                    supports_rgb=supports_rgb,
                    online=pd_online,
                    power=pd_on,
                    brightness=pd_bri,
                    rgb=pd_rgb if pd_rgb is not None else (255, 255, 255),
                )
            seen.add(pd.device_id)

        missing = set(self.devices) - seen
        if missing:
            for dev_id in missing:
                self.devices[dev_id].online = False
            _LOGGER.warning(
                "Cync did not return %d previously-known device(s): %s",
                len(missing),
                ", ".join(self.devices[d].name for d in missing),
            )

    # -- State push from the cloud / local -----------------------------------

    def _apply_hardware_report(
        self,
        st: CyncDeviceState,
        new_online: bool,
        new_on: bool,
        new_bri: int,
        new_rgb: Optional[tuple[int, int, int]],
    ) -> bool:
        """Record a real hardware state report, wake any verifier, and update state."""
        now = time.monotonic()
        self._last_push = now
        self._ever_received_state_push = True

        st.confirmed_power = new_on
        st.confirmed_brightness = new_bri
        st.last_confirmed_at = now
        if new_online:
            st.last_online = now

        pending = self._pending_cmds.get(st.switch_id)
        if pending is not None:
            check_bri = st.supports_brightness or st.is_fan
            pending.last_reported_power = new_on
            pending.last_reported_brightness = new_bri
            if pending.matches(new_on, new_bri, check_bri):
                pending.confirmed = True
                self._pending_cmds.pop(st.switch_id, None)
                pending.confirmed_event.set()
            else:
                if now - pending.sent_at < COMMAND_ECHO_GRACE_SECONDS:
                    # Brief echo grace window immediately after sending a packet:
                    # ignore likely pre-command packets still in flight.
                    return False
                pending.saw_mismatch = True
                pending.mismatch_event.set()

        if st.online != new_online:
            _LOGGER.debug(
                "%s is now %s", st.name, "online" if new_online else "offline"
            )

        changed = (
            st.online != new_online
            or st.power != new_on
            or st.brightness != new_bri
            or (new_rgb is not None and st.supports_rgb and st.rgb != new_rgb)
        )
        st.online = new_online
        st.power = new_on
        st.brightness = new_bri
        if new_rgb is not None and st.supports_rgb:
            st.rgb = new_rgb
        if changed:
            st.last_change = now

        return changed

    def _handle_state_update(self, updated: dict) -> None:
        """Callback fired by pycync whenever device state arrives from the cloud."""
        self._last_push = time.monotonic()
        changed_any = False

        for dev_id, pdev in updated.items():
            st = self.devices.get(dev_id)
            if st is None:
                continue

            new_online, new_on, new_bri, new_rgb = _read_device_state(
                pdev, st.supports_brightness, st.supports_rgb, st.is_fan
            )
            if self._apply_hardware_report(st, new_online, new_on, new_bri, new_rgb):
                changed_any = True

        if changed_any:
            self.async_set_updated_data(self.devices)

    def note_command(self, switch_id: int, on: bool) -> None:
        """Backwards-compatible hook; prefer async_send_command()."""
        st = self.devices.get(switch_id)
        if st is None:
            return
        gen = self._cmd_gen.get(switch_id, 0) + 1
        self._cmd_gen[switch_id] = gen
        self._pending_cmds[switch_id] = _PendingCommand(
            generation=gen, desired_power=on, sent_at=time.monotonic()
        )

    # -- Diagnostics ---------------------------------------------------------

    def diagnostics_snapshot(self) -> dict:
        """Return a JSON-serializable snapshot of connection & device health."""
        now = time.monotonic()

        def ago(ts: float) -> float | None:
            return round(now - ts, 1) if ts else None

        online = sum(1 for d in self.devices.values() if d.online)

        mesh_query: dict[str, Any] = {}
        if self._cync is not None:
            try:
                mesh_query = self._cync.diagnostics()
            except Exception as err:  # noqa: BLE001 - diagnostics must never raise
                mesh_query = {"error": f"{type(err).__name__}: {err}"}

        devices = []
        for st in self.devices.values():
            devices.append(
                {
                    "switch_id": st.switch_id,
                    "mesh_id": getattr(st.pycync_dev, "mesh_reference_id", None),
                    "name": st.name,
                    "device_type": st.device_type,
                    "kind": "fan" if st.is_fan else "plug" if st.is_plug else "light",
                    "online": st.online,
                    "wifi_connected": bool(getattr(st.pycync_dev, "wifi_connected", False)),
                    "power": st.power,
                    "confirmed_power": st.confirmed_power,
                    "brightness": st.brightness,
                    "supports_brightness": st.supports_brightness,
                    "supports_color_temp": st.supports_color_temp,
                    "supports_rgb": st.supports_rgb,
                    "last_change_s_ago": ago(st.last_change),
                    "last_confirmed_s_ago": ago(st.last_confirmed_at),
                    "last_online_s_ago": ago(st.last_online),
                }
            )
        devices.sort(key=lambda d: (d["online"], d["name"]))

        server_silent_s = (
            round(self._cync.seconds_since_last_data(), 1)
            if self._cync is not None
            else None
        )

        return {
            "connection": {
                "connected": self._cync is not None,
                "reconnecting": self._reconnecting,
                "connected_s_ago": ago(self._connected_at),
                "last_cloud_push_s_ago": ago(self._last_push),
                "last_server_data_s_ago": server_silent_s,
                "stale_threshold_s": STALE_PUSH_SECONDS,
                "server_silence_threshold_s": SERVER_SILENCE_SECONDS,
                "is_stale": server_silent_s is not None
                and server_silent_s > SERVER_SILENCE_SECONDS,
                "reconnect_count": self._reconnect_count,
                "last_reconnect_s_ago": ago(self._last_reconnect_at),
                "poll_interval_s": self.update_interval.total_seconds()
                if self.update_interval
                else None,
                "last_update_success": self.last_update_success,
                "command_stats": dict(self._cmd_stats),
            },
            "mesh_query": mesh_query,
            "options": {
                "assume_available": self.assume_available,
            },
            "local_control": {
                "enabled": self.local_enabled,
                "server_running": self._local_server is not None,
                "dns_server_running": self._dns_server is not None
                and self._dns_server.running,
                "locally_connected_device_ids": (
                    self._local_server.connected_device_ids
                    if self._local_server is not None
                    else []
                ),
                "manages_adguard": bool(self._adguard is not None),
            },
            "summary": {
                "device_count": len(self.devices),
                "online_count": online,
                "offline_count": len(self.devices) - online,
                "offline_devices": [
                    d["name"] for d in devices if not d["online"]
                ],
            },
            "devices": devices,
        }
