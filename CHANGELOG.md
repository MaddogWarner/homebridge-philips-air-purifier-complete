# Changelog

All notable changes to this project are documented here.

This project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [5.1.2] — 01/01/2027

### Fixed

- **Sleep Mode and Display Light (#90):** turning on Sleep Mode no longer sends a separate command
  to turn the display light off, so the purifier keeps its light setting when leaving Sleep (just
  like the Philips app). The Display Light tile in HomeKit now also reports off while the purifier
  is powered off or in Sleep on all models, even when the device continues reporting its remembered
  light level.
- **Speed slider at 100%:** on models without their own speed list, setting the fan to 100% made the
  slider jump to 83%, although the purifier was on its top speed. Top speed now shows as 100% (#71).

---

## [5.1.1] — 30/12/2026

### Fixed

- **Scenes and automations that set Manual and a speed:** the purifier could jump to the requested
  speed and then drop back to medium, because Manual sent its own medium command afterwards. Manual
  now leaves a speed set by the same scene alone (#71). This affected every model except the AC1715.
- **`status` and `sensors` CLI commands on CoAP:** the one-shot status read sends the CoAP Observe
  option again. It was removed in 2.0.4, but some devices may not answer a status request without
  it, so the command could time out on a working purifier (#71). The Homebridge daemon already used
  Observe and is unchanged.

---

## [5.1.0] — 29/11/2026

### Added

- **Per-model CoAP speed ladders:** on local CoAP, the plugin now recognises the model in the
  device's `D01S05` status field and uses that model's own fan speeds, Auto command and display
  light key. Covered: AC0651, AC0850, AC0950/AC0951, AC2210/AC2220/AC2221, AC3210/AC3220/AC3221,
  AC3420/AC3421, AC3737, AC4220/AC4221, AMF765 and AMF870. The HomeKit speed slider is split
  evenly across the model's speeds (for example sleep, speed 1–5 and turbo on the AC2221).
  Models without a profile behave as before. The model data comes from
  [ha-philips-airpurifier](https://github.com/ruaan-deysel/ha-philips-airpurifier) and
  [homebridge-philipsair-platform](https://github.com/atdr/homebridge-philipsair-platform). This
  project hasn't tested it on these devices yet, so please report any model that misbehaves.

---

## [5.0.2] — 26/11/2026

### Fixed

- **CoAP command deadline on Python 3.11:** a CoAP command could occasionally keep retrying past
  its 6-second limit, because Python 3.11's `asyncio.wait_for` can lose the deadline's
  cancellation when a reply arrives at the same moment. Requests now use `asyncio.timeout`. This
  also fixes an intermittent CI failure in `test_retries_are_bounded_by_overall_deadline`.

---

## [5.0.1] — 26/11/2026

### Fixed

- **CoAP mode readback:** a local CoAP purifier reporting mode code `1` (manual speed 1 on
  AC22xx/AC095x) is no longer shown as Auto in HomeKit. Code `1` means Auto only for Air+ cloud
  devices (AC0650); Air+ cloud and HTTP mappings are unchanged.

---

## [5.0.0] — 25/11/2026

This is the first published release since 4.2.0, so it also includes everything listed under
4.3.0 below.

Install is now zero-touch: no install scripts, no pip, no virtual environment. The only
requirement is Python 3.11+, which most Linux-based Homebridge hosts already have.
This release prepares the plugin for Homebridge Verified status. Every protocol, HomeKit service
and config option from 4.3.0 works as before.

### Breaking

- **Install scripts removed.** `preinstall.sh` and `postinstall.sh` are gone, and so is the
  plugin-local `.venv`. The Python dependencies are bundled instead (see Changed). Homebridge
  Verified forbids install scripts that modify the user's system.
- **Legacy `accessories[]` mode removed.** It has been disabled by default since v3.2.3. The
  `PHILIPS_AIR_ALLOW_LEGACY_ACCESSORY=1` rollback no longer exists. A leftover entry makes
  Homebridge log `No plugin was found for the accessory "PhilipsAirPurifier"` and carry on.
  Move it to `platforms[].devices[]` (see README).
- **`PHILIPS_AIR_SKIP_PYTHON_PREINSTALL` and npm's `--python` option** no longer do anything, as
  there's no install step. Use `pythonPath` or `PHILIPS_AIR_PYTHON` to pick a Python.
- **Custom `apiScriptPath`:** a replacement script now needs the plugin's `aioairctrl/` and
  `vendor/` folders beside it, and a copy of an old v4 script that imports `Cryptodome` won't run.
  Leave `apiScriptPath` blank unless you maintain your own script.

### Changed

- **Bundled dependencies:** `aiocoap` 0.4.17 and `paho-mqtt` 2.2.0 now ship in `vendor/`. They're
  pinned in `requirements.txt` together with the sha256 of each published wheel.
  `scripts/vendor.py` installs those wheels with `pip --require-hashes` and checks every file
  against the wheel's RECORD. CI rebuilds `vendor/` the same way and fails on any added, missing
  or modified file. Their licence texts ship in `vendor/LICENSES/` and are listed in
  `THIRD_PARTY_NOTICES.md`.
- **pycryptodomex replaced** by a pure-Python AES-CBC (`aioairctrl/aes.py`). It's tested against
  FIPS-197 and SP 800-38A vectors, and against outputs recorded from the v4.3.0 code for CoAP
  encryption, HomeID AES and the full HTTP DH/AES client (key exchange, command encryption and
  reply decryption). Encrypted traffic is byte-for-byte identical.
- **CoAP transports are pinned** to the set the v4 virtual environment always used (TCP, TLS and
  UDP). On the system Python, aiocoap would otherwise pick transports based on whatever optional
  packages the host has installed, and an old system `websockets` package stops CoAP connecting.
- **Node.js 22, 24 and 26** are supported (was 24+ only). CI runs the tests on each Node version
  with Python 3.11 and 3.14, without pip-installing anything the tests need. It also installs the
  packed tarball on Linux and macOS and starts the real daemon for each local protocol.
- **Python detection** moved to `python-runtime.js`, shared by the plugin and the settings UI. It
  also finds `python` and the `py` launcher on Windows.
- **No bytecode in the plugin folder:** the daemon's `__pycache__` now goes to
  `<Homebridge storage>/philips-air-purifier/pycache`, as Homebridge Verified requires.
- **Packaging for Homebridge Verified:** `homebridge` is a dev dependency only (it was a peer
  dependency), `package.json` has a `homepage`, and `config.schema.json` uses a schema-level
  `required` list instead of per-field `"required": true/false`.

### Added

- **Environment panel** in Plugin Settings: shows which Python each device will use and, when
  none is usable, why (for example "Python 3.10.12, older than 3.11") and how to fix it.

### Fixed

- **No Python, no retry loop:** a missing Python used to restart the daemon every 5–60 s forever.
  The plugin now logs one error with the reason and the fix, and leaves the accessories Not
  Responding until Homebridge restarts.
- **Python too old:** a clear message instead of a traceback, both in the log and from the CLI.
- **A broken aiocoap only disables CoAP:** HTTP, HomeID and Air+ devices keep working.

---

## [4.3.0] — 23/11/2026

### Fixed

- **CoAP Auto mode:** selecting Auto on a CoAP purifier sent mode `1` instead of `0`.
- **CoAP hangs:** CoAP requests now time out (4 s per request, 6 s per control command including
  retries). A lost UDP reply or an offline purifier no longer blocks every later command, and an
  offline purifier now reports "not connected" at startup within about 4 s.
- **CoAP live updates:** a command arriving during a reconnect could permanently stop push updates.
  The observation is now supervised and restarted, and it is renewed if the purifier sends nothing
  for 10 minutes.
- **Daemon restarts:** a daemon that crashed before becoming ready was restarted twice, so restart
  chains multiplied. A daemon that hit the startup timeout was left running, and a restart pending
  at shutdown could start a daemon after Homebridge had stopped. Each failure now triggers exactly
  one restart, and stopped daemons are killed (SIGKILL after 5 s if needed).
- **Air+ orphans:** the Air+ daemon now exits when Homebridge goes away, instead of staying
  connected to the cloud.
- **One bad device:** an invalid device entry (for example a hostname instead of an IPv4 address)
  no longer stops the other devices from loading. The custom settings UI now validates the IP
  address and Air+ device UUID before saving.
- **Failed commands:** HomeKit now reverts to the previous state when a command fails, instead of
  showing a state the purifier never reached.
- **No Response:** the purifier and air-quality tiles show "No Response" while the device is
  unreachable, instead of stale values.
- **Late commands:** commands that waited too long behind a slow one are dropped instead of being
  sent late, and every command now replies within 12 s.
- **Mixed-up status messages:** status messages from background threads can no longer merge onto
  one line and be lost.
- **Air+ token handling:** token refresh is now thread-safe, refreshes only on HTTP 401 (not on any
  network error), and refreshes before model lookups.
- **Air+ setup wizard:**
  - Calls to Philips now time out after 15 s instead of hanging.
  - A redirect URL from a different login attempt is rejected.
  - The consent-page fallback only ever contacts `accounts.home.id`.
  - The token file is written through an exclusive, randomly named temporary file.
- **CLI:** reports an error and a non-zero exit code when the purifier rejects a command.
- The CoAP client key now wraps at `FFFFFFFF` instead of raising an error.

### Changed

- **Air+ token location:** new token files are saved in Homebridge's storage directory, so they are
  included in Homebridge backups and survive Docker container re-creation. Existing tokens in
  `~/.homebridge` continue to be used.
- **Air+ serial number:** Air+ accessories use the device UUID as their serial number instead of
  `cloud`.
- **Python dependencies:** these are now listed in `requirements.txt`, and `paho-mqtt` is capped
  below 3.
- **npm package:** cut from 1.8 MB to 74 kB. It no longer ships tests, CI files or the icon.
- **CI and security checks:**
  - Python tests now run with their dependencies installed.
  - `pip-audit` and Bandit now fail the build.
  - Semgrep findings go to Code Scanning.
  - CodeQL now covers Python.
  - Publishing runs in a separate, pinned job with a tag-to-version check.

---

## [4.2.0] — 03/11/2026

### Fixed

- Air+ setup rejects missing or empty refresh tokens before saving a token file and asks the user to log in again.

- OFF automations now keep the purifier off when HomeKit also replays saved manual mode and fan
  speed values. Mode and nonzero speed writes in the same 1.5 s batch are ignored, and pending
  slider or power-on mode writes are cancelled when OFF arrives.
- The AC1715 LED switch now shows off when the purifier is off, even when it reports a saved
  nonzero light setting. Power commands refresh the switch immediately on success. Normal LED
  startup behavior and manual settings are preserved without sending an extra light command.
- AC1715 models no longer expose a child-lock control or send unsupported child-lock commands,
  including when a cached control or older scene still requests one.
- Identical mode requests from an automation's TargetState and RotationSpeed now share one
  pending command, including during power-on. Unchanged child-lock writes are skipped; failed
  lock writes restore the cached state so subsequent requests can retry.
- Air+ setup now accepts device identifiers returned as `id` as well as `uuid`, so devices
  discovered after email/code login can be added without a missing UUID error. Device names,
  model names, and device-list response shapes now match those supported by the Python setup.
- Home app scenes/automations that set the purifier to **Auto** no longer flip it back to a manual
  speed. HomeKit replays every characteristic in a scene, including the `RotationSpeed` captured
  when the scene was created; that speed write landed after `mode auto` and won. Speed writes that
  arrive within 1.5 s of an AUTO `TargetAirPurifierState` write are now ignored (0%/power-off is
  still honored). This timing guard also ignores a manual slider adjustment made within 1.5 s
  of selecting Auto; wait for that window to pass before selecting a manual speed.
- Automations that turn the purifier **on and set a manual speed** in one step no longer end up in
  Auto. Power-on and mode travel on different Air+ channels, so the mode landed while the device was
  still starting and its power-on default (Auto) won. Mode writes are now held 1.5 s after a
  power-on, and the plugin re-sends the requested mode once if the first status report after
  power-on shows it did not stick.
- Keep the command lock active during the power-on settle delay so an incoming status update
  cannot clear the pending mode retry before the mode command is sent.
## [4.1.1] - 2026-10-14

### Security

- Token files are created owner-only from the start; device IDs are validated before use in file paths.

### Fixed

- Writing to the background daemon after it exits no longer risks an unhandled error.

### Added

- SECURITY.md.

---

## [4.1.0] — 26/08/2026

### Added

- **AC1715 Air+ Cloud:** model-aware mode values, fan-speed controls, display-light handling and
  control messages, gated on the daemon-reported model identifier so other models retain their
  existing behaviour.

### Fixed

- Air+ model recovery no longer performs blocking network I/O on the asyncio event loop, and emits
  actionable warnings before a command falls back to the generic mode mapping.
- Air+ reconnect tests no longer contact the Philips device API.

---

## [4.0.2] — 25/08/2026

### Fixed

- **Air+ Cloud:** the daemon now stops when Homebridge stops it. Its SIGINT/SIGTERM handlers were
  registered on one event loop and the daemon was then run on another, so the signal was never
  delivered — but installing the handlers had already replaced the process default, so the signal
  was swallowed instead of terminating the process. Every restart left the previous daemon alive,
  each one holding its own MQTT session against the same device.

### Added

- Regression tests covering daemon shutdown signalling.

---

## [4.0.1] — 25/08/2026

### Fixed

- **Air+ setup wizard:** the Homebridge UI login completes again. It asked Gigya for
  `/accounts.socialize.getIDs`, which CDC answers with `Permission denied`; it also discarded the
  CDC session cookies and resumed the login at the address the authorise redirect pointed to
  instead of the OIDC continue endpoint. The wizard now performs the same handshake as
  `scripts/airplus_setup.py`.
- **Air+ setup wizard:** token files written by the wizard now contain the `id_token` that 4.0.0
  requires. Without it the daemon stopped with `Token file has no id_token; rerun
  scripts/airplus_setup.py` immediately after a successful-looking setup. Setup now fails with a
  clear error when Philips omits the identity token, instead of writing an unusable token file.

### Added

- Regression tests for the setup wizard backend, run by `npm test` alongside the Python suite.

---

## [4.0.0] — 24/08/2026

### Breaking Changes

- **Air+ Cloud:** Existing users must re-run `scripts/airplus_setup.py` once for each purifier after
  upgrading. Existing token files do not contain the `id_token` now required to derive the Philips
  MQTT user ID, so the daemon cannot connect until setup writes a new token file.

### Fixed

- Persist refreshed Air+ identity tokens and retry MQTT user-ID discovery once after an HTTP 401.
- Fail Air+ setup explicitly when Philips omits the required identity token.
- Keep raw upstream authentication response bodies out of Homebridge logs.

---

## [3.3.1] — 19/07/2026

### Changed

- Lowered the minimum supported Python runtime from 3.12 to **3.11**. Nothing in the plugin or its
  dependencies (`aiocoap` requires 3.10+, `pycryptodomex` 3.7+, `paho-mqtt` 3.7+) needs 3.12; the
  previous floor was arbitrary and blocked the official Homebridge base images, which ship Debian 12
  "bookworm" with Python 3.11 and have no `python3.12` apt package.
- `PYTHON_MIN_VERSION` (the single source of truth in `index.js`, `preinstall.sh`, and
  `postinstall.sh`) is now `3.11`. Added explicit `python3.11` candidates to the Python finder in all
  three places.

### Fixed

- Corrected README and installer guidance for Homebridge base-image users: install steps now use
  `sudo apt install python3 python3-venv` (already Python 3.11 on bookworm) instead of the
  non-existent `python3.12` package, and CLI examples use `python3`.

### Documentation

- Documented that Apple Private Relay (`*@privaterelay.appleid.com`) addresses may never receive the
  Air+ verification code email, with workarounds (real account email, iCloud+ alias, or the browser
  login fallback).

---

## [3.3.0] — 18/06/2026

### Added

- Air+ Cloud login now uses a server-side email + verification code flow by default. This avoids
  the desktop browser deep-link mismatch where users could only copy a `home.id` web-client code,
  which SAP CDC rejects as `invalid_grant` when exchanged with the Philips Air app client.
- The Homebridge custom UI and `scripts/airplus_setup.py` both support the new OTP flow and then
  reuse the existing device picker/token-file write path.

### Changed

- Kept the browser redirect-copy login as an advanced fallback in the custom UI and behind
  `python scripts/airplus_setup.py --browser` for CLI users.
- Added redacted Air+ auth redirect diagnostics when `PHILIPS_AIRPLUS_DEBUG=1` is set, so live
  handshake issues can be traced without writing authorisation codes or login tickets to logs.

---

## [3.2.5] — 15/06/2026

### Fixed

- Air+ Cloud login: extract the authorisation code directly from the URL the user pastes —
  whether it is the `com.philips.air://loginredirect?code=…` deep link or the `accounts.home.id`
  consent/proxy page — by parsing the query string, then the URL fragment, then a regex fallback.
  The v3.2.4 approach refetched the proxy page server-side, which could never succeed because the
  authorisation code is bound to the user's authenticated browser session; that refetch is now only
  a last resort. This is the fix for testers who reported the proxy page error after approving access.
- Air+ Cloud login: reworded the on-screen steps so the `accounts.home.id` URL is presented as an
  equally valid thing to paste, not a fallback, since many desktop browsers never leave the
  `com.philips.air://` URL in the address bar.

---

## [3.2.4] — 15/06/2026

### Fixed

- Air+ Cloud login: detect and handle the Philips consent proxy page URL
  (`accounts.home.id/authui/client/proxy?mode=afterConsent&…`) that some browsers navigate to
  instead of the `com.philips.air://loginredirect?code=…` deep-link redirect. The server now
  fetches the proxy page server-side and attempts to extract the authorisation code automatically.
  If the code cannot be extracted, a clear error explains exactly where to find the correct URL.
- Air+ Cloud login: rewrote the step-by-step instructions to explain that the browser will try to
  open the Philips Air app, that the address bar will show the `com.philips.air://` URL at that
  moment, and that both the deep-link URL and the Philips proxy page URL can be pasted.
- Air+ Cloud login: improved the generic "No authorisation code found" error to include specific
  guidance on what URL to look for and where.

---

## [3.2.3] — 15/06/2026

### Changed

- Legacy top-level `accessories[]` entries are no longer served by default. The compatibility shim
  now logs a migration error and returns no HomeKit services, which stops old accessory config from
  keeping duplicate or orphaned purifiers alive after migrating to the v3 platform.
- Added `PHILIPS_AIR_ALLOW_LEGACY_ACCESSORY=1` as a temporary rollback switch for users who need
  one more start on the old accessory path while moving config into `platforms[].devices[]`.

---

## [3.2.2] — 15/06/2026

### Fixed

- Fixed a Homebridge crash loop when restoring cached purifier accessories after the first
  successful v3 platform startup. Optional HomeKit characteristics are now reused instead of
  added again on restored services.
- Corrected package lockfile version metadata after the v3.2.1 release.

---

## [3.2.1] — 15/06/2026

### Fixed

- Replaced the broken native schema form device editor with a fully custom device manager UI.
  Config UI X v5.24.0 does not correctly load existing array item values into either `tabarray`
  or `array` layout types, making the native form unusable for editing saved devices. The new
  custom UI reads and writes the `devices[]` array directly via `homebridge.getPluginConfig()` /
  `updatePluginConfig()`, bypassing the schema form entirely.
- Clicking the "Plugin Config" button now opens the full custom UI (device manager + Air+ OAuth)
  instead of the broken native tabarray form. Requires `"customUi": true` in `config.schema.json`
  for Config UI X v5 to route through the custom UI.
- The "clicking Add Device creates new devices" UX bug is eliminated — the Add Device button is
  now a clearly labelled `+ Add Device` button at the bottom of the Devices panel.
- Each device card shows the correct name, protocol, host, and protocol-specific fields (HomeID
  credentials, Air+ UUID/token) loaded from the saved config.

### Changed

- `config.schema.json` gains `"customUi": true` (needed by Config UI X v5 to route Plugin Config
  clicks through the custom UI iframe, not the native schema form modal).
- `homebridge-ui/public/index.html` rewritten as a full device manager: per-device cards with
  collapsible forms, protocol-aware conditional fields, Add / Remove device support, and the
  existing Air+ OAuth flow.
- `headerDisplay` updated to point users to Plugin Settings for the full experience.
- `eslint.config.js` ignores `test-*.cjs` files (local Playwright test scripts).

---

## [3.2.0] — 15/06/2026

### Added

- Restored native Homebridge GUI device configuration for CoAP, HTTP, HomeID, and Air+ Cloud
  devices using a tabbed `devices[]` form with protocol-specific fields.
- Kept the Air+ OAuth login flow as a lightweight **Login with Air+ (cloud devices)** helper that
  writes the token file and adds the selected device to the native form.

### Changed

- Removed the **Additional Devices JSON** field from the GUI. Existing `additionalDevicesJson`
  configs continue to merge at runtime for v3.1 backwards compatibility.
- Stopped the custom UI from owning normal device add/edit/delete operations; the native schema
  form is now the single source of truth for saved device configuration.

---

## [3.1.1] — 14/06/2026

### Added

- Added an **Additional Devices JSON** fallback field to the normal Plugin Config modal so users can
  add or override purifier entries when Homebridge does not expose the custom Plugin Settings cog.

### Fixed

- Added clear validation errors for malformed **Additional Devices JSON** in the custom UI server.
- Replaced SHA-1 with SHA-256 for deterministic custom UI device row keys.

---

## [3.1.0] — 14/06/2026

### Added

- Replaced the Air+-only custom UI with a full **Plugin Settings** device manager for CoAP,
  HTTP, HomeID, and Air+ devices.
- Added add/edit/delete support for platform `devices[]` without using the broken Homebridge
  auto-generated nested array form.
- Added HomeID-aware settings in the custom UI, including HTTPS, client ID, client secret, and
  encryption key handling. Saved HomeID secrets are preserved without being returned to the
  browser unless replaced or explicitly cleared.
- Kept the Air+ OAuth setup flow inside the new device manager and now updates existing Air+
  devices when the same Air+ UUID is selected again.

### Changed

- Updated the config schema banner and README to direct users to **Plugin Settings** for device
  setup. The **JSON Config** tab remains supported for manual edits and bulk migration.
- Clarified the custom device editor submit button text and blocked Air+ setup while local device
  edits are staged but not saved.
- Documented that deleting an Air+ device from Plugin Settings removes the config entry but leaves
  the Air+ token file on disk for manual cleanup.

---

## [3.0.3] — 14/06/2026

### Fixed

- Removed `devices[]` from the config schema so the Homebridge visual Plugin Config form no
  longer renders an incorrect nested array editor. Devices are configured via the **JSON Config**
  tab; the visual form now only exposes the platform name. The `headerDisplay` banner and README
  are updated to direct users accordingly.

---

## [3.0.2] — 14/06/2026

### Fixed

- Expanded the README migration guide with before/after JSON examples for CoAP, HTTP/HomeID,
  and Air+ cloud configurations.

---

## [3.0.1] — 14/06/2026

### Fixed

- Restored temporary legacy accessory registration so existing `accessories[]` config entries
  continue to load during migration instead of producing `No plugin was found for the accessory`.
- Simplified the platform config schema rendering by removing the custom `devices[]` layout that
  could duplicate and overlap fields in the Homebridge UI.
- Stopped `airplus-cloud` devices without `airplusDeviceUuid` from entering a daemon restart loop.
  The plugin now logs a configuration warning and waits for the Air+ Setup Wizard or manual UUID
  configuration.

---

## [3.0.0] — 14/06/2026

### Breaking Changes

- Changed the plugin type from `accessory` to `platform`. Config migration is required:
  move each `accessories[]` entry into the platform `devices[]` array. See the README
  migration guide.
- HomeKit accessory identity will be lost after migration. Existing purifiers will appear
  as new accessories in the Home app and must be re-added to rooms, scenes, and automations.

### Added

- Platform plugin support so the Air+ Setup Wizard is accessible from the Homebridge UI
  plugin menu via Plugin Settings.
- Stable UUID generation: Air+ cloud devices are keyed on `airplusDeviceUuid`, while
  CoAP/HTTP/HomeID devices are keyed on `host`.
- Automatic stale accessory cleanup when a device is removed from the platform `devices`
  array and Homebridge restarts.
- Clean daemon shutdown for all configured devices when Homebridge shuts down.

---

## [2.4.1] — 14/06/2026

### Fixed

- Added a prominent callout in the per-accessory config form directing Air+ cloud users to the
  Air+ Setup Wizard (Plugin Settings → gear icon). The wizard was already present but not
  discoverable from the accessory configuration form.
- Corrected icon URL capitalisation in `config.schema.json` (MadDogWarner → MaddogWarner).

---

## [2.4.0] — 14/06/2026

### Added

- **Philips Air+ cloud MQTT protocol** (`airplus-cloud`) for devices registered in the
  Philips Air+ app (e.g. AC0650/10, AC1715). Uses OAuth2/PKCE → AWS IoT MQTT over WebSocket.
  State updates push within ~2 seconds via MQTT subscription.
- `scripts/airplus_setup.py` — interactive CLI to complete the OAuth2/PKCE flow, list registered
  devices, and save tokens to `~/.homebridge/philips-airplus-{uuid}.json`.
- `scripts/probe_devices.py` — standalone stdlib-only script that tests all three local protocols
  (CoAP port 5683, HTTP DH/AES, HomeID) against a list of device IPs and prints a pass/fail report.
- New `paho-mqtt>=2.1` Python runtime dependency (installed automatically by `postinstall.sh`).
- New config options `airplusDeviceUuid` and `airplusTokenFile` for `airplus-cloud` accessories.
- Air+ MQTT power field `D0310D` is now normalised to `D03102` in `parse_status()` so the same
  IPC shape is produced for all protocols.
- Homebridge UI wizard for Air+ cloud device setup — no SSH or terminal required. Accessible
  from the plugin's Settings page in the Homebridge web UI.

---

## [2.3.0] — 2026-05-24

### Added

- Added explicit `homeid-http` protocol support for HomeID/Condor local HTTP devices.
  This path supports HTTP or HTTPS, PhilipsCondor 401 challenge authentication, optional
  HomeID AES payload encryption, and merged polling of `status`, `air`, and `fltsts`.
- Added HomeID configuration fields: `useHttps`, `clientId`, `clientSecret`, and
  `encryptionKey`. HomeID secrets are passed to the Python daemon via environment
  variables rather than command-line arguments.
- Added `probe-homeid` CLI diagnostic command to probe HomeID HTTP/HTTPS endpoints
  without changing device state.
- Added focused Python unit tests for CoAP/HTTP/HomeID status normalisation,
  HomeID AES encryption, and PhilipsCondor authentication response generation.

### Fixed

- Restored the normalised `mode_name` field in Python sensor output while keeping
  `mode` compatible with the JavaScript HomeKit mapping.
- Added clearer HTTP diagnostics for endpoint status and decrypt failures without
  logging secrets or encrypted payloads.
- Replaced private `ssl._create_unverified_context()` with `ssl.create_default_context()`
  (`check_hostname=False`, `verify_mode=CERT_NONE`) for HomeID HTTPS devices with
  self-signed certificates.
- Removed duplicated HomeID mode mapping; both HTTP and HomeID control paths now share
  `HTTP_MODE_VALUES`.

---

## [2.2.0] — 2026-05-23

### Added

- HTTP protocol support for Philips AC1xxx-series devices (e.g. AC1715) that do not implement
  CoAP. Set `"protocol": "http"` in your Homebridge accessory configuration to use this mode.
  HTTP devices use 10-second polling instead of CoAP Observe push updates.
- New `protocol` config option (`"coap"` | `"http"`, default `"coap"`). Each accessory
  configures its protocol independently, so mixed households (AC1715 + AC3858) work without
  any shared state.

---

## [2.1.0] — 2026-05-18

### Changes

- Removed dead `mode !== null` predicate from `SPEED_TO_MODE.find()` in the RotationSpeed setter — redundant since the unreachable `{ max: 0, mode: null }` entry was removed in 2.0.3.
- Extended the `PYTHON_MIN_VERSION` single-source-of-truth fix to `preinstall.sh` and `postinstall.sh`: both scripts now derive the Python version tuple from `PYTHON_MIN_VERSION` using bash string operators (`%%.*` / `#*.`), eliminating the separate hardcoded `(3, 12)` tuples in `python_version_ok()` and the postinstall verify step.

---

## [2.0.5] — 2026-05-18

### Changes

- Made `PYTHON_MIN_VERSION` the single source of truth for Node-side Python runtime validation by deriving the embedded Python version tuple from the display string.

---

## [2.0.4] — 2026-05-18

### Changes

- Removed the CoAP Observe option from one-shot status reads in `aioairctrl/coap/client.py` so CLI diagnostics no longer create unused Observe subscriptions.
- Left the dedicated `observe_status()` path unchanged for the Homebridge daemon's real-time CoAP Observe updates.

---

## [2.0.3] — 2026-05-18

### Changes

- Changed `preinstall.sh` to warn about unsupported Node.js or Python versions without blocking npm/Homebridge UI installation.
- Extended Python discovery in `preinstall.sh` for Docker/NAS deployments: checks `PHILIPS_AIR_PYTHON`, npm's `--python` setting (`npm_config_python`), common absolute paths (`/opt/homebrew`, `/usr/local`, `/usr/bin`), and Synology-style paths.
- Added `PHILIPS_AIR_SKIP_PYTHON_PREINSTALL=1` environment variable to bypass the Python preinstall check in managed environments where `pythonPath` is configured after installation.
- Fixed listener leak in `DaemonHandler.start()`: `readyHandler` is now removed from the readline interface when the 20-second startup timeout fires.
- Removed unreachable `{ max: 0, mode: null }` entry from `SPEED_TO_MODE` in `index.js`.
- Updated README troubleshooting to explain expected preinstall warnings and how to provide an explicit Python path when npm has a restricted `PATH`.

---

## [2.0.2] — 2026-05-18

### Changes

- Excluded `.claude/` directory from npm package (contained only local tooling config, no secrets).

---

## [2.0.1] — 2026-05-18

### Breaking Changes

- Raised the supported Node.js runtime to Node.js 24 or newer.
- Raised the supported Python runtime to Python 3.12 or newer.

### Changes

- Updated the installer to find Python 3.12+, create/recreate the plugin virtual environment with that runtime, and verify the runtime before reporting success.
- Added a `preinstall` check that fails npm install early when Node.js 24+ or Python 3.12+ is not available.
- Replaced the old `aiocoap==0.4.1` pin with `aiocoap>=0.4.17,<0.5` and added an explicit `pycryptodomex>=3.23,<4` range for Python 3.12 compatibility.
- Replaced shell-based Python dependency probing in `index.js` with `execFileSync()` argument-based execution, improving compatibility with paths containing spaces and reducing shell injection risk.
- Added Python runtime validation for user-supplied `pythonPath` values.
- Updated development lint tooling to ESLint 9 flat config for modern Node.js compatibility.
- Updated README requirements, compatibility notes, CLI examples, and Homebridge UI schema text for Node.js 24 and Python 3.12+.
- Added OpenAI Codex as a contributor.

---

## [1.0.1] — 2026-05-17

### Changes

- Added plugin icon (`icon.png`) — displays in the Homebridge UI plugin settings panel and on the npm package page
- Excluded source icon file from npm package to reduce published package size

---

## [1.0.0] — 2026-05-17

Initial release of `homebridge-philips-air-purifier-complete`.

### Highlights

- **Bundled aioairctrl** — The [betaboon/aioairctrl](https://github.com/betaboon/aioairctrl) CoAP library is included in the plugin package. Users no longer need to separately `pip install aioairctrl`.
- **Automated Python environment setup** — An npm `postinstall` hook creates a virtual environment and installs `aiocoap` and `pycryptodomex` automatically on `npm install` or Homebridge UI install.
- **Simplified configuration** — Only `name` and `host` are required. `pythonPath` and `apiScriptPath` are retained as optional advanced overrides.

### Features (from prior forks)

- Power on/off, Auto/Manual/Sleep/Medium/Turbo fan modes
- Sleep Mode as a dedicated HomeKit switch (sets Sleep mode, dims display)
- Real-time PM2.5 air quality sensor with AQI rating
- Display light control (Off / Dim / Bright)
- Child lock
- HEPA filter and pre-filter life percentage with change alerts
- CoAP Observe push updates — no polling
- Daemon auto-restart with exponential backoff (5s → 10s → 30s → 60s)
- Homebridge 2.0+ and Node.js 18+ compatible

### Bug Fixes (in bundled aioairctrl)

- **`encryption.py`** — Added minimum-length validation in `decrypt()` to prevent silent corruption on short payloads
- **`encryption.py`** — `DigestMismatchException` now includes key and digest values in its message for easier debugging
- **`client.py`** — Fixed return type annotation: `set_control_value` and `set_control_values` annotated as `-> bool` (were incorrectly `-> None`)
- **`client.py`** — `_sync()` now raises `ValueError` on empty client key response instead of silently proceeding
- **`cli.py`** — Fixed `e.split("=")` → `e.split("=", 1)` in the `set` command to correctly handle values containing `=` characters

### Bug Fixes (in philips_air_api.py)

- Fixed `status, _ = await self._client.get_status()` — `get_status()` returns a single `dict`, not a tuple. The incorrect unpacking would raise `ValueError` in CLI mode. Fixed to `status = await self._client.get_status()`.

---

## Prior History

Changes made in [MadDogWarner/homebridge-philips-air-purifier](https://github.com/MadDogWarner/homebridge-philips-air-purifier) before this combined release are not repeated here. That repo's history serves as the prior changelog.
