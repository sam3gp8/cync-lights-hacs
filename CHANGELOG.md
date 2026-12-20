# Changelog

All notable changes to this integration are documented here. Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versioning follows [Semantic Versioning](https://semver.org/) (MAJOR.MINOR.PATCH — patch for fixes, minor for new features, major for breaking changes).

## [1.8.1] - 2026-12-19

Fixes Issue [#10](https://github.com/sam3gp8/cync-lights-hacs/issues/10), reported and diagnosed by [@locolbd](https://github.com/locolbd).

### Fixed
- **Light strips and café string lights (device types 71–76) created as `switch` entities instead of `light` entities.** `const.py` hardcoded `PLUG_TYPE_IDS = set(range(64, 78))`, which swept indoor light strips (71–72), outdoor neon light strips (73–74), and café string lights (75–76) onto the `switch` platform (stripping brightness, color temperature, and RGB control) while missing `PlugOutdoorGen3` (111) and `SingleChipPlugTCOGen1` (172). `PLUG_TYPE_IDS` is now derived directly from `pycync/devices/device_types.py` (`{64, 65, 66, 67, 68, 69, 111, 172}`) so it stays in sync with the device table.
- **Note for upgrading users:** After restarting Home Assistant, affected type 71–76 strips/café lights will appear as new `light.*` entities (and type 111/172 plugs as `switch.*` entities). The old entities from the previous platform may remain orphaned in Home Assistant's entity registry and can be deleted manually. *(The second issue noted on #10—plugs flipping back to `off` on state refreshes—was already resolved in `1.8.0` via `CyncPlug` state parsing and coordinator handling.)*

## [1.8.0] - 2026-12-19

Fixes lights staying on after a turn-off command and physical wall-switch/plug flips going unregistered in Home Assistant, and adds active hardware state verification with automatic command retries.

### Added
- **Hardware state verification and automatic command retries.** `light`, `switch`, and `fan` commands now go through `CyncCoordinator.async_send_command()`, which waits for a real hardware confirmation (`PIPE_SYNC` `0xdb`, `SYNC` `0x43`, or `0x52` status page) instead of optimistically marking the light off right after writing bytes to the socket:
  - Confirms in under a second on the happy path when the device pushes state back.
  - If no confirmation arrives within `0.85s`, actively queries the device/hub for its current state.
  - If the device reports a mismatching state (e.g. still ON after `turn_off`), rejects the command (`0x7b`/`0x78` non-zero status), or stays silent, automatically retries with escalating multi-hub coverage (3 inline attempts, plus up to 2 tracked background retries).
  - Newer commands for the same device cleanly supersede in-flight retries, and if all retries fail the entity state reflects actual confirmed hardware state instead of falsely showing off.
  - Works across both cloud and local-control paths (with automatic cloud fallback on retry if local control does not confirm).
- **Target-first and escalating multi-hub command routing.** Wi-Fi devices (e.g. type 52 wall switches and type 68 plugs) now receive attempt 1 directly over their own Wi-Fi connection rather than always relaying through the first hub in the home list; retries escalate to additional Wi-Fi hubs in the home to bridge Bluetooth mesh gaps.
- **Expanded diagnostics** (`mesh_query.device_status_pushes`, `command_acks`, `command_nacks`, `pong_count`, `last_server_data_s_ago`, `status_responsive_hubs`, `connection.command_stats`, and per-device `mesh_id`, `wifi_connected`, `confirmed_power`, `last_confirmed_s_ago`).
- **Automated test suite** (`tests/test_cync_reliability.py`) covering real captured packets, TCP fragmentation, multi-hub routing, physical flips, and command verification/retries.

### Fixed
- **Physical switch and plug flips completely unregistered.** Three compounding bugs prevented wall switches (such as Gen1 type 52 toggle switches) and plugs (type 68) from ever reflecting real state:
  - `pycync/devices/devices.py`: wall switches, plugs, and fan switches fell through to generic `CyncDevice` with no `is_on`/`update_state()` support; added `CyncSwitch`, `CyncPlug`, and `CyncFan`.
  - `pycync/tcp/packet_parser.py`: `SYNC` (`0x43`) and `QUERY_DEVICE_STATUS_PAGES` (`0x52`) skipped all devices where `DeviceType.is_light()` was false, and `PIPE_SYNC` (`0x83`) + `DEVICE_STATUS` (`0xdb`) packets (how Cync pushes per-device state changes and paginated status replies in practice) were dropped as `NotImplementedError`. Multi-entry `SYNC` packets also truncated after the first entry.
  - `coordinator.py`: `_handle_state_update()` and `_load_devices()` hardcoded `new_on = False` for every non-`CyncLight` device, discarding switch and plug power updates and preventing `last_change` from ever updating.
- **5-minute reconnect storm (`reconnect_count` climbing continuously) and state wipe on reconnect.** The coordinator previously tore down and rebuilt healthy idle connections every 300s whenever no state push arrived, wiping known power state back to `False` and interrupting commands in flight. Liveness now tracks actual TCP server traffic (PING/PONG heartbeats + OS `SO_KEEPALIVE`), only reconnecting when the socket goes silent (>120s), initial probes fail, or previously-working status polling stalls; reconnects also preserve known power state until live packets arrive.
- **Status polling (`0x52`) stuck at 0 responses on Gen1 switch homes.** Polling previously only queried the first device in the home list and falsely marked devices missing from partial pages offline. It now handles `0x52` responses delivered via both `PIPE` (`0x73`) and `PIPE_SYNC` (`0x83`), prioritizes non-Gen1-switch hubs (e.g. plugs/bulbs) and rotates across hubs to discover status-responsive hubs, ignores non-page `0x52` payloads, and preserves online status for unlisted devices.
- **TCP stream fragmentation and local-server `0x83`/`0xdb` parsing.** `CyncTcpProtocol.data_received()` now buffers partial TCP reads across chunks instead of dropping fragmented packets, and `local_server.py` routes `PIPE_SYNC` (`0x83`) frames through its inner-frame parser supporting both `0x52` and `0xdb`.

## [1.7.0] - 2026-11-05

Local control now works on real hardware, thanks to [@ForkAndSpooner](https://github.com/ForkAndSpooner) (#8), who tested against ~50 devices. Also documents local control in the README, including that the Home Assistant host must use a direct upstream resolver rather than the integration's own DNS server.

### Fixed
- **Local control never worked on real hardware - three causes, found with ~50 Cync devices (bulbs type 169/153, dimmers type 36/37) on a single home.**
  - **Devices never connected: current firmware asks DNS for `cm-sec.gelighting.com`.** The built-in DNS server only answered `cm.gelighting.com`, so every device resolved the secure host through the real resolver and went straight back to the cloud after a power cycle. The DNS server now also answers `cm-sec.gelighting.com` and the legacy `cm-ge.xlink.cn`. Note for anyone running this: the Home Assistant host itself must *not* resolve through that DNS server, because the cloud client in `pycync` connects to `cm-sec.gelighting.com` too - give the host a direct upstream resolver (Settings -> System -> Network) and point only the router/DHCP at it.
  - **Every local command failed with `int too big to convert`.** `local_command_target()` returned the 32-bit cloud device id as the mesh id, but the PIPE command packs the per-home mesh id into 2 bytes (the cloud path sends `mesh_reference_id`). Commands and incoming PIPE status records are now keyed by `pycync_dev.mesh_reference_id`, matching the cloud path; a device that is not itself connected is reached through any locally connected WiFi device, as the cloud does with its hub device. With this, 20-25 devices stayed connected locally and reported state back within 0.3-2 s.
  - **A cloud reconnect started a second DNS server on port 53.** The first one kept the port and the coordinator lost its handle (`dns_server_running: false` in diagnostics while queries were still being answered, and `Address in use` in the log). A reconnect now leaves a running DNS server alone.
- **A brightness command alone did not wake an off bulb.** Moving a slider up from 0 sends `turn_on` with `brightness`, which became a bare `set_brightness`; Cync dimmer switches wake up on that, bulbs do not (they store the level and stay off). When the device is off, `turn_on` now sends power-on before the level, the same sequence the Cync app uses. Applies to the cloud and the local path.

## [1.6.1] - 2026-09-29

### Fixed
- **Misleading "invalid two-factor code" when the real problem is the password.** Cync's login endpoint returns the same `400` whether a two-factor code is genuinely required or the password is simply wrong/expired, and it emails a 2FA code either way. The flow always read that `400` as "two-factor required," so a changed/expired Cync password would send a code, prompt for it, and then fail as if the *code* were wrong — sending people to re-request codes that could never work (see #6, self-diagnosed by the reporter). The OTP step description and the `invalid_otp` error now say plainly that a code which keeps failing most likely means the password has changed or expired, and to go back and re-enter it. Strings-only change; no behavior change to the auth flow itself (Cync's API doesn't distinguish the two cases, so the guidance is the fix).

## [1.6.0] - 2026-09-21

### Added
- **Built-in DNS server for local control — no AdGuard/Pi-hole/router rewrite needed.** A new option (Configure → **"Run a built-in DNS server"**) makes the integration answer `cm.gelighting.com` with the Home Assistant host's IP and forward every other lookup to an upstream resolver (configurable, default `1.1.1.1`). With it on, physical Cync devices connect to the local server without any external DNS add-on or hand-edited rewrite.
  - Listens on UDP **and** TCP port 53 on the Home Assistant IP. If the port can't be bound (already in use, permission, bridged network) the failure is logged and the cloud connection is unaffected — it never tears down the integration.
  - Requires **local control** enabled and the Home Assistant **IP address** set (validated in the options flow); takes priority over the AdGuard option when both are on.
  - **One network step is still required and cannot be automated:** point your router/DHCP at the Home Assistant host as the DNS server for your Cync devices (ideally scoped to their subnet/VLAN) — Home Assistant can only answer queries that are actually sent to it. Diagnostics report `local_control.dns_server_running`.
  - New module `dns_server.py`; new options `enable_dns` and `dns_upstream`.

## [1.5.0] - 2026-09-21

### Added
- **"Assume available" option** (Settings → Devices & Services → Cync Lights → Configure). When enabled, entities stay available and controllable whenever the cloud connection is healthy, instead of being gated on each device's reported online flag. This unblocks hardware that is online and controllable in the Cync app but that Home Assistant shows as permanently "unavailable" — confirmed via the 1.4.1 diagnostics on a real account: `sync_pushes` flowing (the cloud session is alive and pushing) but `status_responses: 0` (the mesh status query the integration relies on to learn per-device online state is never answered for these Gen1 Wi‑Fi wall switches, type 52). Commands from Home Assistant use the same cloud/hub path the app uses, so with this option on those switches become usable. Default off, so setups where online reporting works are unchanged. The option's state is included in the diagnostics download (`options.assume_available`).

### Note
This is an opt-in workaround, not a fix for the underlying gap: for these devices the Cync cloud does not answer the bulk status query (while it does deliver live `SYNC` pushes and accepts commands), so the integration cannot learn their true online/on state and reports on/off optimistically. Root-causing why the status query goes unanswered needs a packet capture against this hardware.

## [1.4.1] - 2026-09-20

### Added
- **Message counters in the `mesh_query` diagnostics block.** Building on 1.4.0, diagnostics now also report `probe_responses`, `status_responses`, `sync_pushes`, `parse_error_count`, and `last_parse_error`. On a healthy-looking connection where devices are still unavailable and `probe_completed`/`hub_available` are both true with no `last_state_query_error`, these settle the last ambiguity:
  - `status_responses: 0` **and** `parse_error_count: 0` → the cloud is accepting the connection but never answering the mesh state query. That is a **stale Cync account session**; re-authenticate (the new **Reconfigure** action, or the official Cync app). No integration change can make the cloud push state it is withholding.
  - `parse_error_count` > 0 with `last_parse_error` set → the cloud **is** replying but the reply can't be decoded — a protocol gap in the parser, with the exact error captured for a fix.
  - `status_responses` > 0 while devices are still offline → the mesh genuinely reports those devices offline.

## [1.4.0] - 2026-09-20

### Added
- **On-demand re-authentication ("Reconfigure").** The integration now offers a **Reconfigure** action (Settings → Devices & Services → Cync Lights → ⋮ → Reconfigure) that re-signs in to Cync and reloads the connection **without deleting and re-adding the integration**. Unlike the existing reauth prompt — which only appears when the stored credentials are outright rejected — this is available at any time, including the common case where the connection looks healthy but devices are stuck unavailable (a stale Cync account session). It performs a full fresh login (handling 2FA if prompted), re-establishes the cloud session, and re-probes devices. Matches the existing account by Cync account ID so you can't accidentally attach a different account.
- **`mesh_query` block in the diagnostics download.** Diagnostics now report `probe_completed` (did any device answer the initial probe), `hub_available` (is there a device that can bridge the Bluetooth mesh to Wi-Fi), and `last_state_query_error` (the exception from the most recent state query, if any). This pinpoints *why* devices read unavailable while `connection` looks healthy: if `probe_completed`/`hub_available` are false or an error is present, the cloud is not answering the state query — typically a stale Cync account session (use Reconfigure above, or re-authenticate the official Cync app) — rather than an integration fault.

### Fixed
- **Silent infinite wait when the cloud never reports online devices.** `_fetch_hub_device` waited forever (`while not self._device_statuses_updated: sleep(1)`) for the initial device probe to report a Wi-Fi-connected device. When the Cync server accepts the login but never sends probe responses — the classic **stale account session** — that wait never returned, so the mesh state query never ran, no state was ever pushed, and every device stayed "unavailable" with nothing logged. The wait is now bounded (`HUB_PROBE_TIMEOUT_SECONDS`, 15s) and raises `NoHubConnectedError` with a message pointing at the likely cause, which the 1.3.2 logging then surfaces.

## [1.3.2] - 2026-09-20

### Fixed
- **All devices stuck "unavailable" while the cloud connection is healthy.** A single unrecognized entry in a mesh state response would abort parsing of the *entire* response, so no device's online/state was updated and every entity stayed unavailable — even though `connection` reported healthy. This is the failure mode where a diagnostics download shows `last_cloud_push_s_ago` equal to `connected_s_ago` (no state push has ever been received since connecting) and every device with `last_change_s_ago: null`, which is distinct from the stale-account-session case documented in 1.1.3 (where pushes still flow).
  - `packet_parser.py`: both the mesh status-page parser (`QUERY_DEVICE_STATUS_PAGES`) and the live SYNC parser now **skip** a mesh id they can't map to a known cloud device (e.g. a device removed from the account but still physically in the mesh, or a group/scene entry) instead of raising `ValueError`. Previously that exception propagated up to `data_received`, which discarded the whole packet, dropping the state update for every other device in it.
- **Silent state-refresh failures.** `Cync.update_device_states()` runs the mesh-state query as a detached `asyncio` task, so any exception it raised (e.g. `NoHubConnectedError`, or a timeout waiting on the mesh reply) was swallowed with no log and no way to tell why devices weren't updating. The task now logs its failures so the cause is visible in the Home Assistant log.

## [1.3.1] - 2026-07-28

### Fixed
- **hassfest validation failures.**
  - `strings.json` / `translations/en.json`: the `adguard_url` field label contained a URL (`http://homeassistant.local:3000`), which hassfest's translation check rejects (field labels can't contain URLs). Removed all URLs from the string files — the label is now just "AdGuard Home URL" and the port hint is given in plain words in the step description.
  - `manifest.json`: ensured `codeowners` is `["@sam3gp8"]` with the leading `@` (hassfest requires the `@` prefix). If you pushed an earlier build where this read `["sam3gp8"]`, this corrects it.

No functional change to the integration.

## [1.3.0] - 2026-07-28

### Added
- **Local control (experimental, opt-in).** A new options page (Settings → Devices & Services → Cync Lights → Configure) can run a local TLS server that impersonates `cm.gelighting.com`, so physical Cync devices connect to Home Assistant and can be controlled without an internet connection. When enabled:
  - If you use **AdGuard Home**, the integration manages the required DNS rewrite for you automatically — enter your AdGuard URL and credentials and it points `cm.gelighting.com` at Home Assistant, and removes that rewrite again when local control is disabled or the integration is removed. No hand-editing AdGuard's rewrite list.
  - If you don't use AdGuard, the local server still runs; you point `cm.gelighting.com` at Home Assistant in whatever DNS you do use (the log states the target).
  - Commands automatically prefer the local path for any device currently connected to the local server, and fall back to the cloud for devices that aren't. State pushed by locally-connected devices updates HA directly.
  - A self-signed certificate for the local server is generated automatically (Cync firmware doesn't verify it).
  - Diagnostics now include a `local_control` block (enabled, server running, which device IDs are locally connected, whether AdGuard is being managed).
- New modules: `local_server.py` (the corrected protocol server), `adguard.py` (AdGuard Home rewrite API client), `cert.py` (self-signed cert generation).

### Fixed
- The local server's protocol handling — the reason this never worked in the earlier add-on. The old implementation sent malformed **version-0** response bytes (`0x18` login-ack, `0x28` handshake-ack, `0xAB`, `0xD8`) where Cync firmware requires **version-3** responses (`0x1b`, `0x2b`, `0xab`, `0xdb`), and it misclassified `0xA3` (a PROBE request) as a "legacy connect". A device that logged in, received a bad ack, and never got a correct PROBE reply would hang and drop at its firmware timeout — the ~15-second disconnect. Response bytes are now derived from the same `(type << 4) | (is_response << 3) | version` formula the working cloud client uses, verified against the vendored pycync protocol code.

### ⚠️ Important — not yet hardware-verified
The protocol fix above is derived from and cross-checked against pycync's working cloud protocol, but as of this release it has **not been confirmed against a physical device holding a stable connection**. The disconnect *should* be resolved, but this is the exact problem that defeated the earlier add-on, so treat local control as experimental until a device is observed staying connected and responding to commands with the cloud path blocked. The **cloud connection is unaffected** and remains the default — local control is entirely opt-in, and nothing here changes behavior unless you enable it.

## [1.2.0] - 2026-07-28

### Added
- **In-place reauthentication.** When the integration's saved Cync sign-in stops working, Home Assistant now shows a "Reconfigure"/reauth prompt (a notification on the integration, and the entry marked as needing attention) where you re-enter your Cync password — no more deleting and re-adding the integration. The flow reuses the existing 2FA step if your account prompts for a code, and matches the reauthenticated credentials to the existing entry by Cync account ID so you can't accidentally attach a different account.
  - The coordinator now raises `ConfigEntryAuthFailed` (instead of a generic retryable error) in the three places auth can genuinely fail: fresh login rejected, a restored token the server has invalidated (it first retries a full password login automatically, and only prompts if that also fails), and a rejected token refresh. Any of these triggers the reauth prompt.
  - Added a duplicate-account guard: setting up or reauthenticating uses the Cync account ID as the entry's unique ID, so the same account can't be configured twice.

### Note
This addresses the integration's *own* stored credentials going stale. It does **not** replace re-authenticating the official Cync app in the separate case where the Cync **account session** has gone stale on Cync's servers (healthy `connection` in diagnostics but devices still offline) — see the README troubleshooting section. The two are different layers; this feature covers the one the integration controls.

## [1.1.3] - 2026-07-28

### Added
- **Troubleshooting section in the README.** Documents how to read a diagnostics download to tell the two failure modes apart: an unhealthy integration↔cloud connection (`is_stale`, `last_update_success`, `reconnect_count`) versus a healthy connection where devices still show unavailable — the latter being a stale **Cync account session**, resolved by re-authenticating the official Cync app, not by anything in the integration. Also covers single-device offline cases and how to enable debug logging (including that pycync logs under its own namespace).

No integration code changed. This documents a diagnosis confirmed from real diagnostics captures: with a fully healthy `connection` block, 5 devices reported offline purely because the Cync account session had gone stale; re-authenticating the Cync app brought all 14 back online, and live state pushes were confirmed working (`last_cloud_push_s_ago` decoupled from `connected_s_ago`).

## [1.1.2] - 2026-07-28

### Changed
- Replaced `icon.png` and `logo.png` with the official Cync mark artwork. `icon.png` is normalized to 256×256 for the HACS tile. No integration code changed.

## [1.1.1] - 2026-07-28

### Added
- Repo-root `icon.png` (256×256) and `logo.png` (512×512) with the Cync mark, so HACS shows a proper tile image for the integration instead of a placeholder.
- `CONTRIBUTING.md` with bug-report guidance that points to the new diagnostics download.

### Changed
- The distributed repo archive now extracts with its contents at the top level (`custom_components/`, `hacs.json`, `README.md`, `icon.png`, … directly at the archive root, with no wrapper folder) — matching the standard HACS repository layout. Extract it straight into an empty repo and the tree is correct with nothing to move. No integration code changed.

## [1.1.0] - 2026-07-23

### Added
- **Downloadable diagnostics.** Home Assistant now shows a "Download diagnostics" option on the Cync Lights config entry and on each Cync device (Settings → Devices & Services → Cync Lights → three-dot menu, or the same menu on an individual device page). Built specifically to make the intermittent "device became unavailable" problem debuggable after the fact — capture a download at the moment a device is showing unavailable and the cause is usually visible in the connection section.
  - **Connection block:** whether the cloud connection is live, seconds since the last state push from the cloud, whether that has crossed the staleness threshold, total reconnect count, seconds since the last reconnect, the poll interval, and the coordinator's `last_update_success`. If devices are dropping because the cloud has gone quiet, `last_cloud_push_s_ago` climbing past `stale_threshold_s` (300s) shows it directly.
  - **Summary block:** device/online/offline counts and an explicit list of which devices are currently offline.
  - **Per-device records:** type, capabilities, current power/brightness, and — key for this problem — how many seconds ago each device last changed state and was last seen online. Offline devices are listed first.
  - Credentials and tokens (`username`, `password`, `access_token`, `refresh_token`, `authorize`, `user_id`) are redacted from the download. All timestamps are relative ("seconds ago") rather than wall-clock, so no location/timezone data leaks either.
- Coordinator now tracks reconnect count, connection timestamp, and per-device last-change / last-online timestamps to support the above.

## [1.0.6] - 2026-07-23

### Fixed
- **HACS download failed with `No manifest.json file found 'custom_components/None/manifest.json'`.** The literal `None` in that path is HACS reporting that it could not resolve the integration's domain — it does so by listing `custom_components/*/` at the **repository root** and reading `domain` from the manifest inside. Getting `None` means nothing was found there.
  - Cause: the distributed repo archive wrapped everything in a top-level `cync-lights-hacs/` folder. Committing that folder as-is produces `<repo-root>/cync-lights-hacs/custom_components/cync_lights/` on GitHub — one level too deep for HACS, which only ever looks at `<repo-root>/custom_components/`.
  - The repo archive now has its contents at the archive root (`custom_components/`, `hacs.json`, `README.md`, … with no wrapper directory), so extracting it into a cloned repo produces the layout HACS requires.

### Note
No integration code changed in this release. The version bump exists so a clean release tag can be published — the `1.0.5` tag's tree has the wrong layout and HACS caches per-ref repository structure.

## [1.0.5] - 2026-07-23

### Fixed
- **Manual install failed with a missing `manifest.json`.** The distributed zip was packaged with the *repository* at its root, so extracting it into `/config/custom_components/` produced `/config/custom_components/cync-lights-hacs/custom_components/cync_lights/manifest.json`. Home Assistant looks for `manifest.json` directly inside `/config/custom_components/<domain>/`, found a folder without one, and refused to load the integration. Releases now additionally ship an install-ready archive whose root **is** the `cync_lights` folder, so it extracts straight into `/config/custom_components/` with the correct depth.
- Removed `aiohttp` from `manifest.json` `requirements`. It is bundled with Home Assistant core, and declaring it (with a version constraint, no less) makes HA attempt a pip resolution during setup — which can fail or conflict in constrained environments and prevent the integration from loading. Nothing about the code changes; `pycync` still imports `aiohttp` from core.
- Normalized `manifest.json` key ordering to what `hassfest` expects (`domain`, `name`, then remaining keys alphabetically).

## [1.0.4] - 2026-06-29

### Fixed
- **Devices getting permanently stuck "unavailable", with no log output from the integration.** Several separate problems compounded here:
  - **No periodic polling.** The coordinator was created with `update_interval=None` and an `async_refresh_states()` helper that was never actually scheduled — a leftover from the add-on conversion, where a `_refresh_loop()` task handled this. State therefore arrived *only* via pycync's push callback, with nothing to recover if that stopped.
  - **No recovery after a dropped connection.** pycync reconnects its own TCP socket (`_read_task_finished` retries after 10s), but nothing re-syncs device state afterwards. Devices whose `is_online` flag flipped to `False` during the outage stayed `False` indefinitely, which is exactly what surfaces as a permanently unavailable entity. The coordinator now tracks when the cloud last pushed anything and rebuilds the entire connection if it has gone quiet for `STALE_PUSH_SECONDS` (5 minutes).
  - **No token refresh.** `Cync.refresh_credentials()` existed but was never called, so an expiring access token would silently kill the connection. Now refreshed automatically when within 24 hours of expiry, and the new token is persisted back to the config entry.
  - **Effectively no logging.** The only `_LOGGER` calls in the integration were exception handlers in the config flow, so a healthy-but-idle integration genuinely produced zero output — matching the reported "no activity even with a reload". pycync's own messages also log under the `pycync.*` logger namespace rather than `custom_components.cync_lights`, so filtering by this integration hid them. Connect, reconnect, device load, token refresh, per-device online/offline transitions, and poll cycles are now all logged.
- Entities no longer raise `KeyError` out of a property if a device is briefly absent from the coordinator cache; they fall back to their last known state and read as unavailable instead. `_load_devices()` also now updates existing device records in place rather than clearing and rebuilding the dict, so entity references survive a reconnect.
- `available` now also reflects coordinator health (`last_update_success`), so a dead cloud connection shows as unavailable rather than a stale on/off state.
- Removed a stray `{pycync` directory that was being shipped inside `custom_components/cync_lights/` — an artifact of a `mkdir` brace-expansion that silently failed under `/bin/sh` when the package was first scaffolded.

### Changed
- Default poll interval is now 60s (was an unused 30s constant).

To see the new diagnostics, add this to `configuration.yaml` and restart:

```yaml
logger:
  logs:
    custom_components.cync_lights: debug
    pycync: info
```

## [1.0.3] - 2026-06-29

### Fixed
- **Root cause of the recurring "Home ID not found on user account" error.** The traceback finally showed it plainly: the failing code was executing from `/usr/local/lib/python3.14/site-packages/pycync/...` — a real, separately-installed `pycync` package (almost certainly a dependency of Home Assistant's own official Cync integration), not our vendored copy at `custom_components/cync_lights/pycync/`.
  - Every file inside our vendored `pycync/` used absolute imports internally (e.g. `from pycync.tcp.command_client import CommandClient`). Since `pycync` also exists as a real top-level package in this environment, Python's import resolver could bind those internal cross-references to the *other* package instead of a sibling file in our own copy.
  - In practice this meant a device object built by *our* `Cync`/`Auth` classes could end up with a `_command_client` attribute that was an instance from the *real* package — which has its own separate, never-populated `device_storage`. Every command attempt failed because that module's home registry was empty for the user, regardless of how correct our own `device_storage` was.
  - Converted all internal imports across `pycync/` (9 files: `__init__.py`, `cync.py`, `tcp/packet_parser.py`, `tcp/tcp_manager.py`, `tcp/command_client.py`, `devices/devices.py`, `devices/groups.py`, `devices/controllable.py`, `devices/device_storage.py`) to relative imports (`from .x import y` / `from ..x import y`), so the vendored copy can never resolve to anything other than itself, regardless of what else is installed in the environment.
  - Verified in isolation: `device_storage` now resolves to the identical module object no matter which file inside the package imports it.

The two previous attempts at this error (v1.0.1's `int()` cast fix) were real and worth keeping, but were treating a symptom — type mismatches inside *our own* `device_storage` — when the actual failures were happening inside a *different* `device_storage` entirely.

## [1.0.2] - 2026-06-29

### Added
- One-click "Open in HACS" badge in the README, using the official My Home Assistant redirect service. Opens HACS directly to this repository's download page instead of requiring people to manually paste the repo URL into HACS's custom repositories dialog.

## [1.0.1] - 2026-06-29

### Fixed
- `light.async_turn_on` / `async_turn_off` crashed with `'CyncDevice' object has no attribute 'turn_on'` for plain on/off devices (e.g. type 52 WiFi switches). pycync only attaches `turn_on()`/`turn_off()` to its `CyncLight` subclass — base `CyncDevice` objects need to go through the command client's `set_power_state()` instead. `light.py` now checks `isinstance(pd, CyncLight)` and falls back accordingly.
- Commands intermittently failed with `Home ID <id> not found on user account <id>` even though the account and device were correct. Root cause: `pycync/auth.py` built the `User` object straight from the REST API's raw JSON (`user_info["user_id"]`) with no type cast, while the saved-token restore path in `coordinator.py` explicitly cast to `int`. A fresh login and a restored session could end up registering/looking up the same user's homes under two different dict key types (`"123"` vs `123`), causing lookups to silently miss.
  - `auth.py`: both login paths now cast `user_id` to `int` at the source.
  - `pycync/devices/device_storage.py`: added a `_norm()` helper so every lookup/store function normalizes `user_id` to `int` before touching the internal dict, closing off this class of bug regardless of caller.

## [1.0.0] - 2026-06-29

### Added
- Initial release. Converted from the standalone `cync-lights-bridge` Home Assistant OS add-on into a native HACS integration.
- Config flow setup (email + password, with a second step for two-factor codes).
- Native `light`, `switch`, and `fan` entities backed by a `DataUpdateCoordinator` connected to the Cync cloud.
- Device classification by `device_type_id` (plugs: 64–77, fans: 113–116, everything else: light).
- Token persistence in the config entry — no repeated 2FA prompts after restarts.
- Vendored `pycync` cloud client (cloud TCP connection to `cm-sec.gelighting.com:23779`, same approach as cync-lan).
