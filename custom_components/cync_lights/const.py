"""Constants for the Cync Lights integration."""
from homeassistant.const import Platform

from .pycync.devices.device_types import DEVICE_TYPES, DeviceType

DOMAIN = "cync_lights"

CONF_OTP = "otp"

# -- Local control (optional) --------------------------------------------------
# When enabled, the integration runs a local TLS server impersonating
# cm.gelighting.com and (optionally) manages an AdGuard Home DNS rewrite so
# physical devices connect to Home Assistant instead of the Cync cloud.
# When set, entities stay available (controllable) whenever the cloud
# connection is healthy, instead of being gated on each device's reported
# online flag. Some hardware (e.g. Gen1 Wi-Fi wall switches) is controllable
# through the cloud/hub and shown online in the Cync app, yet never answers the
# mesh status query the integration uses to learn online state - so it reads as
# permanently "unavailable" in HA. This option makes those devices usable.
CONF_ASSUME_AVAILABLE = "assume_available"

CONF_ENABLE_LOCAL = "enable_local"
CONF_HOST_IP = "host_ip"                # HA's LAN IP that devices should reach
CONF_MANAGE_ADGUARD = "manage_adguard"  # let the integration set the DNS rewrite
CONF_ADGUARD_URL = "adguard_url"
CONF_ADGUARD_USERNAME = "adguard_username"
CONF_ADGUARD_PASSWORD = "adguard_password"

# Built-in DNS server: instead of AdGuard/Pi-hole/router, the integration can run
# its own DNS server that answers the Cync host with HA's IP and forwards every
# other query upstream. The user still points their DHCP/router at HA as the DNS
# server for the Cync devices - HA can only answer queries that reach it.
CONF_ENABLE_DNS = "enable_dns"
CONF_DNS_UPSTREAM = "dns_upstream"
DEFAULT_DNS_UPSTREAM = "1.1.1.1"

# Hostname the Cync devices dial out to; the redirect (AdGuard rewrite or the
# built-in DNS server) points this at the Home Assistant host.
CYNC_DEVICE_HOST = "cm.gelighting.com"

LOCAL_SERVER_PORT = 23779

PLATFORMS = [Platform.LIGHT, Platform.SWITCH, Platform.FAN]

DEFAULT_SCAN_INTERVAL = 60  # seconds between forced state refreshes

# If status polling previously worked on this connection but no state has been
# received for this long — despite active polls every DEFAULT_SCAN_INTERVAL —
# treat the cloud session as wedged and rebuild it.
STALE_PUSH_SECONDS = 300

# If the Cync TCP server sends zero bytes (not even PING responses, which are
# sent every 20s) for this long, the socket is dead and must be rebuilt.
SERVER_SILENCE_SECONDS = 120

# Command state verification & retry tuning.
COMMAND_MAX_ATTEMPTS = 5              # Total attempts (1 initial + 4 retries)
COMMAND_INLINE_ATTEMPTS = 3           # Attempts awaited inline before background retries
COMMAND_CONFIRM_TIMEOUT = 2.0         # Seconds to wait for hardware confirmation per attempt
COMMAND_QUERY_DELAY = 0.85            # Seconds before sending an active state query if silent
COMMAND_ECHO_GRACE_SECONDS = 0.5      # Brief window after send to ignore pre-command echoes
COMMAND_MISMATCH_RETRY_DELAY = 0.25   # Pause before retrying after confirmed state mismatch

# Refresh the access token when it's within this many seconds of expiring.
TOKEN_REFRESH_MARGIN = 86400  # 24 hours

# Device classification by Cync device_type_id
# Derived from pycync's DEVICE_TYPES table ({64..69, 111, 172}) so light strips
# and cafe string lights (71-76) remain on the light platform and newer plugs stay
# in sync automatically.
PLUG_TYPE_IDS = {
    type_id
    for type_id, device_type in DEVICE_TYPES.items()
    if device_type is DeviceType.PLUG
}
FAN_TYPE_IDS = {113, 114, 115, 116}

CYNC_CAPABILITY_DIMMING = "DIMMING"
CYNC_CAPABILITY_CCT = "CCT_COLOR"
CYNC_CAPABILITY_RGB = "RGB_COLOR"

# Mireds range used for color_temp conversion (matches Cync's reported range)
MIN_MIREDS = 154
MAX_MIREDS = 370
