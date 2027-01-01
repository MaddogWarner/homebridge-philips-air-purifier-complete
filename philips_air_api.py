#!/usr/bin/env python3
"""
Philips Air Purifier API - Daemon mode for Homebridge integration.

Supports two modes:
1. CLI mode: philips_air_api.py <host> <command> [args...]
2. Daemon mode: philips_air_api.py <host> --daemon
   Uses CoAP Observe or HTTP polling depending on the selected protocol.

Note: aioairctrl is bundled in the aioairctrl/ directory alongside this script.
      aiocoap and paho-mqtt are bundled in vendor/; AES is pure Python, so only
      the Python standard library is needed.
"""
import sys

# Checked before anything else: on older Pythons the bundled aiocoap fails
# with an obscure TypeError instead of a clear message.
if sys.version_info < (3, 11):  # keep in step with PYTHON_MIN_VERSION in python-runtime.js
    sys.exit(f"Python 3.11 or newer is required; this is Python {sys.version.split()[0]}.")

import asyncio  # noqa: E402
import argparse  # noqa: E402
import base64
import hashlib
import json
import os
import secrets
import ssl
import signal
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Dict, Any, Optional

# Importing aioairctrl also puts the bundled vendor/ packages (aiocoap,
# paho-mqtt) on sys.path, so it must come before those imports.
from aioairctrl.aes import AES, pad, unpad

try:
    from aioairctrl.coap.client import Client
    COAP_AVAILABLE = True
except ImportError:
    # Only the CoAP protocol needs aiocoap; HTTP, HomeID and Air+ keep working.
    Client = None
    COAP_AVAILABLE = False

try:
    import paho.mqtt.client as _paho_mqtt
except ImportError:
    _paho_mqtt = None


# Air+ cloud MQTT constants
_AIRPLUS_API_BASE = "https://prod.eu-da.iot.versuni.com/api"
_AIRPLUS_OIDC_TOKEN_URL = "https://cdc.accounts.home.id/oidc/op/v1.0/4_JGZWlP8eQHpEqkvQElolbA/token"
_AIRPLUS_CLIENT_ID = "-XsK7O6iEkLml77yDGDUi0ku"
_AIRPLUS_MQTT_HOST = "ats.prod.eu-da.iot.versuni.com"
_AIRPLUS_MQTT_PORT = 443
_AIRPLUS_MQTT_PATH = "/mqtt"
_AIRPLUS_USER_AGENT = "okhttp/4.12.0 (Android 14; Pixel 7)"


# Constants
PARAM_POWER = "D03102"
PARAM_MODE = "D0310C"
PARAM_LIGHT = "D03104"
PARAM_CHILD_LOCK = "D03103"

MODE_AUTO = 0
MODE_SLEEP = 17
MODE_MEDIUM = 19
MODE_TURBO = 18

LIGHT_OFF = 0
LIGHT_DIM = 115
LIGHT_BRIGHT = 123

HTTP_MODE_VALUES = {
    "auto": {"mode": "A"},
    "sleep": {"mode": "M", "om": "s"},
    "medium": {"mode": "M", "om": "2"},
    "turbo": {"mode": "M", "om": "t"},
}

HOMEID_PORT_STATUS = "status"
HOMEID_PORT_AIR = "air"
HOMEID_PORT_FLTSTS = "fltsts"
HOMEID_PORT_DEVICE = "device"
HOMEID_PORT_SECURITY = "security"
HOMEID_PORT_FIRMWARE = "firmware"

MODE_NAMES = {
    MODE_AUTO: "auto",
    1: "auto",       # Air+ MQTT AC0650 reports auto as 1 (not 0)
    MODE_SLEEP: "sleep",
    MODE_MEDIUM: "medium",
    MODE_TURBO: "turbo",
}

# CoAP command values. Explicit rather than inverted from MODE_NAMES, which
# maps both 0 and 1 to "auto" (1 is Air+ AC0650 only); CoAP auto must be 0.
MODE_VALUES = {
    "auto": MODE_AUTO,
    "sleep": MODE_SLEEP,
    "medium": MODE_MEDIUM,
    "turbo": MODE_TURBO,
}
COAP_MODE_NAMES = {value: name for name, value in MODE_VALUES.items()}

# Per-model local CoAP profiles for current ("dash-less" D03xxx) firmware,
# keyed by the base model the device reports in D01S05 ("AC2221/13" -> AC2221).
#   modes:  mode name -> control values. Status readback picks the first
#           entry whose values all match, so "auto" is listed first.
#   slider: manual modes, slowest first, spread evenly over RotationSpeed.
#   light:  display light key and scheme ("dim" = 0/115/123, "onoff" = 0/100).
# Data from ruaan-deysel/ha-philips-airpurifier device_models.py and const.py
# @ 88462aa (Apache-2.0), with the AC0850 D0310A pairing and the AC0651 and
# AC4220 ladders from atdr/homebridge-philipsair-platform (MIT). AC4221/11
# is validated on hardware (#90); other profiles are not yet validated on
# hardware by this project. Models without a profile keep the generic
# MODE_VALUES / D03104 mapping.
PARAM_MODE_A = "D0310A"
PARAM_MODEL_ID = "D01S05"
_SPEEDS_1_TO_5 = {f"speed{n}": {PARAM_MODE: n} for n in range(1, 6)}
_SPEEDS_1_TO_10 = {f"speed{n}": {PARAM_MODE: n} for n in range(1, 11)}
_LIGHT_D03105_DIM = ("D03105", "dim")

_PROFILE_AC0950 = {
    "modes": {
        "auto": {PARAM_MODE: 0},
        "sleep": {PARAM_MODE: 17},
        "medium": {PARAM_MODE: 19},
        "turbo": {PARAM_MODE: 18},
    },
    "slider": ["sleep", "medium", "turbo"],
    "light": _LIGHT_D03105_DIM,
}
_PROFILE_AC2221 = {
    "modes": {
        "auto": {PARAM_MODE: 0},
        "sleep": {PARAM_MODE: 17},
        **_SPEEDS_1_TO_5,
        "medium": {PARAM_MODE: 19},
        "turbo": {PARAM_MODE: 18},
    },
    "slider": ["sleep", *_SPEEDS_1_TO_5, "turbo"],
    "light": _LIGHT_D03105_DIM,
}
# Speed 5 is already the top speed on the AC4220, so Turbo is not on the slider.
_PROFILE_AC4220 = {**_PROFILE_AC2221, "slider": ["sleep", *_SPEEDS_1_TO_5]}
_PROFILE_AMF = {
    "modes": {
        "auto": {PARAM_MODE: 0},
        "sleep": {PARAM_MODE: 17},
        **_SPEEDS_1_TO_10,
        "turbo": {PARAM_MODE: 18},
    },
    "slider": ["sleep", *_SPEEDS_1_TO_10, "turbo"],
    "light": ("D0312D", "onoff"),
}

COAP_MODEL_PROFILES: Dict[str, Dict[str, Any]] = {
    "AC0651": {
        "modes": {
            "auto": {PARAM_MODE: 0},
            "sleep": {PARAM_MODE: 17},
            "medium": {PARAM_MODE: 1},
            "turbo": {PARAM_MODE: 18},
        },
        "slider": ["sleep", "medium", "turbo"],
    },
    "AC0850": {
        "modes": {
            "auto": {PARAM_MODE_A: 2, PARAM_MODE: 0},
            "sleep": {PARAM_MODE_A: 2, PARAM_MODE: 17},
            "turbo": {PARAM_MODE_A: 2, PARAM_MODE: 18},
        },
        "slider": ["sleep", "turbo"],
    },
    "AC0950": _PROFILE_AC0950,
    "AC0951": _PROFILE_AC0950,
    "AC3420": _PROFILE_AC0950,
    "AC3421": _PROFILE_AC0950,
    "AC2210": _PROFILE_AC2221,
    "AC2220": _PROFILE_AC2221,
    "AC2221": _PROFILE_AC2221,
    "AC3210": _PROFILE_AC2221,
    "AC3220": _PROFILE_AC2221,
    "AC3221": _PROFILE_AC2221,
    "AC4220": _PROFILE_AC4220,
    "AC4221": _PROFILE_AC4220,
    "AC3737": {
        "modes": {
            "auto": {PARAM_MODE_A: 2, PARAM_MODE: 0},
            "sleep": {PARAM_MODE_A: 2, PARAM_MODE: 17},
            "speed1": {PARAM_MODE_A: 2, PARAM_MODE: 1},
            "speed2": {PARAM_MODE_A: 2, PARAM_MODE: 2},
            "turbo": {PARAM_MODE_A: 3, PARAM_MODE: 18},
        },
        "slider": ["sleep", "speed1", "speed2", "turbo"],
        "light": ("D03105", "onoff"),
    },
    "AMF765": _PROFILE_AMF,
    "AMF870": _PROFILE_AMF,
}


def _coap_profile(model_id: Any) -> Optional[Dict[str, Any]]:
    """Return the CoAP profile for a model id such as "AC2221/13", if known."""
    base = str(model_id or "").strip().upper().split("/")[0]
    return COAP_MODEL_PROFILES.get(base)


def _coap_profile_mode_name(status: Dict[str, Any], profile: Dict[str, Any]) -> Optional[str]:
    for name, values in profile["modes"].items():
        if all(status.get(key) == value for key, value in values.items()):
            return name
    return None


def _coap_profile_mode_values(mode: str, profile: Dict[str, Any]) -> Dict[str, int]:
    """Control values for a mode name; "medium" falls back to the middle slider step."""
    modes = profile["modes"]
    if mode not in modes and mode == "medium":
        slider = profile["slider"]
        mode = slider[(len(slider) - 1) // 2]
    if mode not in modes:
        raise ValueError(f"Invalid mode: {mode}")
    return modes[mode]


def _coap_light_key(status: Dict[str, Any], profile: Optional[Dict[str, Any]]) -> str:
    """Light key to read/write: the profile's key, unless the device reports D03104 instead."""
    profile_key = profile["light"][0] if profile and profile.get("light") else PARAM_LIGHT
    if profile_key not in status and PARAM_LIGHT in status:
        return PARAM_LIGHT
    return profile_key

AC1715_MODE_NAMES = {
    0: "auto",
    1: "medium",
    2: "fast",
    17: "sleep",
    18: "turbo",
}


def _is_ac1715_model(model_id: Optional[str]) -> bool:
    return str(model_id or "").upper().startswith("AC1715")


def _airplus_mode_to_dcode(
    mode: str,
    model_id: Optional[str] = None,
) -> Optional[int]:
    if _is_ac1715_model(model_id):
        mapping = {
            "auto": 0,
            "medium": 1,
            "fast": 2,
            "sleep": 17,
            "turbo": 18,
        }
    else:
        mapping = {
            "auto": 1,
            "sleep": 17,
            "turbo": 18,
            "medium": 19,
        }

    return mapping.get(mode.lower())


def _airplus_light_key(model_id: Optional[str] = None) -> str:
    return "D03105" if _is_ac1715_model(model_id) else PARAM_LIGHT


def _airplus_control_message(
    props: Dict[str, Any],
    model_id: Optional[str] = None,
) -> tuple[str, int]:
    if _is_ac1715_model(model_id):
        message = {
            "cid": secrets.token_bytes(4).hex(),
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "type": "command",
            "cn": "setPort",
            "ct": "mobile",
            "data": {
                "portName": "Control",
                "properties": props,
            },
        }
        return json.dumps(message, separators=(",", ":")), 1

    message = {
        "cn": "setPort",
        "data": {
            "portName": "Control",
            "properties": props,
        },
    }
    return json.dumps(message), 0

_G = 0xA4
_P = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD1"
    "29024E088A67CC74020BBEA63B139B22514A08798E3404DD"
    "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245"
    "E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE65381"
    "FFFFFFFFFFFFFFFF",
    16,
)


_emit_lock = threading.Lock()


def _emit(obj: Dict[str, Any]) -> None:
    """Write one IPC message as a single JSON line.

    Called from the event loop, worker threads and the Paho network thread.
    print() issues separate writes for the text and the newline, so
    concurrent callers could merge lines and break the JS line-per-message
    parser; one locked write per message keeps every line intact.
    """
    line = json.dumps(obj) + "\n"
    with _emit_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


# Overall bound on one daemon command, kept under the plugin's 15s command
# timeout so the reply arrives before the JS side gives up and rolls back.
COMMAND_TIMEOUT = 12
EXPIRED_COMMAND_ERROR = "Command expired before it could be sent"


def _command_budget(request: Dict[str, Any]) -> Optional[float]:
    """Seconds a daemon command may run, or None if it has already expired.

    The plugin sends ``deadline`` (epoch milliseconds) with each command and
    abandons it after that. Commands are handled one at a time, so a queued
    command can reach the front after its deadline; sending it then would
    flap the device after HomeKit has already rolled back.
    """
    budget = float(COMMAND_TIMEOUT)
    deadline = request.get("deadline")
    if isinstance(deadline, (int, float)) and not isinstance(deadline, bool):
        remaining = deadline / 1000 - time.time()
        if remaining <= 0:
            return None
        budget = min(budget, remaining)
    return budget


async def _run_within(coro, budget: float) -> Any:
    """Await ``coro``, failing with a readable TimeoutError after ``budget`` seconds."""
    try:
        async with asyncio.timeout(budget) as limit:
            return await coro
    except TimeoutError:
        if limit.expired():
            raise TimeoutError(f"Command did not complete within {budget:.1f}s") from None
        raise


_ALLOWED_URL_SCHEMES = ("http", "https")


def _urlopen(request: urllib.request.Request, **kwargs):
    """``urllib.request.urlopen`` restricted to http and https.

    Every URL the plugin opens is built from a fixed http:// or https:// prefix,
    but urllib would also honour file:// and other schemes, so enforce it here.
    """
    scheme = urllib.parse.urlsplit(request.full_url).scheme.lower()
    if scheme not in _ALLOWED_URL_SCHEMES:
        raise ValueError(f"Refusing to open a {scheme or 'scheme-less'} URL")
    # Scheme checked above.
    return urllib.request.urlopen(request, **kwargs)  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # noqa: E501


def _socket_timeout(deadline: Optional[float], default: float = 10) -> float:
    """Timeout for one blocking device request, capped by a monotonic deadline.

    Worker threads cannot be cancelled, so commands run in threads check
    their own deadline: a request is never started once it has passed.
    """
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Command deadline passed before the device request was sent")
    return min(default, remaining)


def _require_coap():
    if not COAP_AVAILABLE:
        raise RuntimeError("aiocoap is required for Philips CoAP support")


def _first_value(status: Dict[str, Any], *keys: str, default: Any = None) -> Any:
    """Return the first present status value from a list of protocol-specific keys."""
    for key in keys:
        if key in status:
            return status[key]
    return default


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if value is None:
        return False
    return str(value).lower() in ("1", "on", "true", "yes", "enabled")


def _as_number(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    try:
        return float(value) if "." in str(value) else int(value)
    except (TypeError, ValueError):
        return default


def _normalise_mode(
    status: Dict[str, Any],
    model_id: Optional[str] = None,
    *,
    protocol: Optional[str] = None,
) -> tuple[Any, str]:
    mode_value = _first_value(
        status,
        PARAM_MODE,
        "mode",
        default=MODE_AUTO,
    )

    if isinstance(mode_value, int):
        if protocol == "coap":
            profile = _coap_profile(model_id or status.get(PARAM_MODEL_ID))
            profile_mode = _coap_profile_mode_name(status, profile) if profile else None
            if profile_mode:
                return mode_value, profile_mode
            return mode_value, COAP_MODE_NAMES.get(mode_value, "unknown")
        if _is_ac1715_model(model_id):
            return mode_value, AC1715_MODE_NAMES.get(
                mode_value,
                "unknown",
            )
        return mode_value, MODE_NAMES.get(mode_value, "unknown")

    mode_text = str(mode_value).lower()
    fan_speed = str(_first_value(status, "om", default="")).lower()

    if mode_text in ("a", "auto"):
        return mode_value, "auto"
    if mode_text in ("s", "sleep") or fan_speed in ("s", "sleep"):
        return mode_value, "sleep"
    if fan_speed in ("t", "turbo", "3"):
        return mode_value, "turbo"
    if mode_text in ("m", "manual") or fan_speed in (
        "1",
        "2",
        "medium",
    ):
        return mode_value, "medium"

    return mode_value, mode_text or "unknown"


def _normalise_light(
    status: Dict[str, Any],
    model_id: Optional[str] = None,
) -> int:
    if _is_ac1715_model(model_id):
        light_value = _first_value(
            status,
            "D03105",
            PARAM_LIGHT,
            "aqil",
            default=LIGHT_OFF,
        )
    else:
        light_value = _first_value(
            status,
            PARAM_LIGHT,
            "aqil",
            default=LIGHT_OFF,
        )

    if light_value in (LIGHT_OFF, LIGHT_DIM, LIGHT_BRIGHT):
        return int(light_value)

    numeric_value = _as_number(light_value, LIGHT_OFF)
    if numeric_value == 0:
        return LIGHT_OFF
    if numeric_value <= 50:
        return LIGHT_DIM
    return LIGHT_BRIGHT


def parse_status(
    raw: Dict[str, Any],
    model_id: Optional[str] = None,
    *,
    protocol: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse raw device status into normalised sensor data."""
    # Normalise Air+ MQTT power field: D0310D → D03102 (same semantics)
    if "D0310D" in raw and "D03102" not in raw:
        raw = dict(raw)
        raw["D03102"] = raw["D0310D"]
    status = raw
    filter_total = status.get("D05408", 9600)
    filter_remaining = status.get("D0540E", filter_total)
    filter_life_percent = (filter_remaining / filter_total * 100) if filter_total > 0 else 0

    cleanup_max_interval = status.get("D05207", 720)
    cleanup_time_until_next = status.get("D0520D", cleanup_max_interval)
    cleanup_percent = (cleanup_time_until_next / cleanup_max_interval * 100) if cleanup_max_interval > 0 else 0

    mode_value, mode_name = _normalise_mode(status, model_id, protocol=protocol)
    profile = _coap_profile(model_id or status.get(PARAM_MODEL_ID)) if protocol == "coap" else None
    if profile:
        light_level = _normalise_light({PARAM_LIGHT: status.get(_coap_light_key(status, profile), LIGHT_OFF)})
    else:
        light_level = _normalise_light(status, model_id)

    parsed = {
        "power": _as_bool(_first_value(status, PARAM_POWER, "pwr", default=0)),
        "mode": mode_name,
        "mode_name": mode_name,
        "pm25": _as_number(_first_value(status, "D03221", "pm25")),
        "iaql": _as_number(_first_value(status, "D03120", "iaql")),
        "tvoc": status.get("tvoc"),
        "light_level": light_level,
        "child_lock": _as_bool(_first_value(status, PARAM_CHILD_LOCK, "cl", default=0)),
        "filter_life_percent": round(filter_life_percent, 1),
        "filter_life_hours": filter_remaining,
        "filter_total_hours": filter_total,
        "cleanup_percent": round(cleanup_percent, 1),
        "cleanup_hours_until_next": cleanup_time_until_next,
        "cleanup_max_interval": cleanup_max_interval,
        "temperature": status.get("temp"),
        "humidity": status.get("rh"),
        "runtime": status.get("Runtime"),
        "wifi_rssi": status.get("rssi"),
    }
    if profile:
        parsed["speed_modes"] = list(profile["slider"])
    return parsed


class PhilipsAirHTTPClient:
    """HTTP client for AC1xxx devices using DH key exchange and AES-CBC payloads."""

    def __init__(self, host: str, port: int = 80):
        self.host = host
        self.port = port
        self._session_key: Optional[bytes] = None

    def _url(self, path: str) -> str:
        return f"http://{self.host}:{self.port}{path}"

    def _require_session_key(self) -> bytes:
        if not self._session_key:
            raise ConnectionError("HTTP session key is not established")
        return self._session_key

    def _encrypt(self, values: Dict[str, Any]) -> bytes:
        data = "AA" + json.dumps(values)
        cipher = AES.new(self._require_session_key(), AES.MODE_CBC, iv=bytes(16))
        return base64.b64encode(cipher.encrypt(pad(data.encode(), 16, style="pkcs7")))

    def _decrypt(self, data: bytes) -> Dict[str, Any]:
        try:
            cipher = AES.new(self._require_session_key(), AES.MODE_CBC, iv=bytes(16))
            decrypted = unpad(cipher.decrypt(base64.b64decode(data)), 16, style="pkcs7")[2:]
            return json.loads(decrypted)
        except Exception as e:
            raise ValueError(f"Failed to decrypt HTTP response from {self.host}: {e}") from e

    def _http(
        self,
        method: str,
        path: str,
        body: Optional[bytes] = None,
        deadline: Optional[float] = None,
    ) -> bytes:
        timeout = _socket_timeout(deadline)
        request = urllib.request.Request(
            self._url(path),
            data=body,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with _urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as e:
            raise ConnectionError(f"HTTP {method} {path} failed with status {e.code}") from e
        except urllib.error.URLError as e:
            raise ConnectionError(f"HTTP {method} {path} failed: {e.reason}") from e

    def connect(self, deadline: Optional[float] = None):
        """Perform the DH key exchange and store the local HTTP session key."""
        private_key = secrets.randbits(256)
        public_key = pow(_G, private_key, _P)
        body = json.dumps({"diffie": format(public_key, "x")}).encode()
        raw = self._http("PUT", "/di/v1/products/0/security", body, deadline)
        response = json.loads(raw)
        server_public_key = int(response["hellman"], 16)
        shared_secret = pow(server_public_key, private_key, _P)
        shared_key = shared_secret.to_bytes(128, byteorder="big")[:16]

        encrypted_key = base64.b64decode(response["key"])
        cipher = AES.new(shared_key, AES.MODE_CBC, iv=bytes(16))
        self._session_key = unpad(cipher.decrypt(encrypted_key), 16, style="pkcs7")[:16]

    def get_status(self) -> Dict[str, Any]:
        raw = self._http("GET", "/di/v1/products/1/air")
        return self._decrypt(raw)

    def set_values(self, values: Dict[str, Any], deadline: Optional[float] = None):
        self._http("PUT", "/di/v1/products/1/air", self._encrypt(values), deadline)


class PhilipsCondorAuth:
    """PhilipsCondor challenge/response authentication for HomeID local HTTP."""

    SCHEME_VARIANTS = ("PhilipsCondor", "PHILIPS-Condor", "Philips-Condor")
    MIN_CHALLENGE_SIZE = 8
    MAX_CHALLENGE_SIZE = 64

    @staticmethod
    def create_credentials(challenge_header: str, client_id: str, client_secret: str) -> str:
        challenge = challenge_header.strip()
        response_scheme = "PhilipsCondor"
        for variant in PhilipsCondorAuth.SCHEME_VARIANTS:
            if challenge.lower().startswith(variant.lower()):
                response_scheme = challenge[:len(variant)]
                challenge = challenge[len(variant):].strip()
                break

        challenge_bytes = base64.b64decode(challenge)
        if not (
            PhilipsCondorAuth.MIN_CHALLENGE_SIZE
            <= len(challenge_bytes)
            <= PhilipsCondorAuth.MAX_CHALLENGE_SIZE
        ):
            raise ValueError(f"Invalid PhilipsCondor challenge size: {len(challenge_bytes)} bytes")

        client_id_bytes = base64.b64decode(client_id)
        client_secret_bytes = base64.b64decode(client_secret)
        digest = hashlib.sha256(challenge_bytes + client_id_bytes + client_secret_bytes).digest()
        response = base64.b64encode(client_id_bytes + digest).decode("utf-8")
        return f"{response_scheme} {response}"


class HomeIDAESCrypto:
    """AES-CBC helper for HomeID local HTTP devices using a persistent hex key."""

    @staticmethod
    def _hex_to_key(hex_key: str) -> bytes:
        key = bytes.fromhex(hex_key.strip())
        if len(key) == 17 and key[0] == 0:
            key = key[1:]
        if len(key) != 16:
            raise ValueError(f"Invalid HomeID AES key length: {len(key)} bytes")
        return key

    @staticmethod
    def encrypt(values: Dict[str, Any], hex_key: str) -> bytes:
        key = HomeIDAESCrypto._hex_to_key(hex_key)
        plaintext = json.dumps(values).encode("utf-8")
        cipher = AES.new(key, AES.MODE_CBC, iv=bytes(16))
        return base64.b64encode(cipher.encrypt(pad(plaintext, 16, style="pkcs7")))

    @staticmethod
    def decrypt(data: bytes, hex_key: str) -> str:
        key = HomeIDAESCrypto._hex_to_key(hex_key)
        cipher = AES.new(key, AES.MODE_CBC, iv=bytes(16))
        plaintext = unpad(cipher.decrypt(base64.b64decode(data.strip())), 16, style="pkcs7")
        return plaintext.decode("utf-8")


class PhilipsHomeIDHTTPClient:
    """HomeID local HTTP/HTTPS client using PhilipsCondor auth and optional AES."""

    def __init__(
        self,
        host: str,
        use_https: bool = False,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        encryption_key: Optional[str] = None,
        product_id: int = 1,
        protocol_version: int = 1,
    ):
        self.host = host
        self.use_https = use_https
        self.client_id = client_id
        self.client_secret = client_secret
        self.encryption_key = encryption_key
        self.product_id = product_id
        self.protocol_version = protocol_version
        self._credentials: Optional[str] = None
        self._ssl_context = self._create_ssl_context() if use_https else None

    @staticmethod
    def _create_ssl_context() -> ssl.SSLContext:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context

    def _url(self, port_name: str, product_id: Optional[int] = None) -> str:
        scheme = "https" if self.use_https else "http"
        pid = self.product_id if product_id is None else product_id
        return f"{scheme}://{self.host}/di/v{self.protocol_version}/products/{pid}/{port_name}"

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        if self._credentials:
            headers["Authorization"] = self._credentials
        return headers

    def _prepare_body(self, values: Optional[Dict[str, Any]]) -> Optional[bytes]:
        if values is None:
            return None
        if self.encryption_key:
            return HomeIDAESCrypto.encrypt(values, self.encryption_key)
        return json.dumps(values).encode("utf-8")

    def _decode_body(self, raw: bytes, port_name: str) -> Dict[str, Any]:
        text = raw.decode("utf-8")
        if self.encryption_key:
            try:
                text = HomeIDAESCrypto.decrypt(raw, self.encryption_key)
            except Exception as e:
                raise ValueError(f"Failed to decrypt HomeID {port_name} response: {e}") from e
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text}

    def _request(
        self,
        method: str,
        port_name: str,
        values: Optional[Dict[str, Any]] = None,
        product_id: Optional[int] = None,
        retry_auth: bool = True,
        deadline: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        timeout = _socket_timeout(deadline)
        request = urllib.request.Request(
            self._url(port_name, product_id),
            data=self._prepare_body(values),
            method=method,
            headers=self._headers(),
        )
        try:
            with _urlopen(
                request, timeout=timeout, context=self._ssl_context
            ) as response:
                return self._decode_body(response.read(), port_name)
        except urllib.error.HTTPError as e:
            if e.code == 401 and retry_auth:
                challenge = e.headers.get("WWW-Authenticate")
                if not (challenge and self.client_id and self.client_secret):
                    raise PermissionError(
                        f"HomeID {method} /{port_name} requires PhilipsCondor credentials"
                    ) from e
                self._credentials = PhilipsCondorAuth.create_credentials(
                    challenge,
                    self.client_id,
                    self.client_secret,
                )
                return self._request(
                    method, port_name, values, product_id, retry_auth=False, deadline=deadline
                )
            if e.code == 429:
                raise ConnectionError(f"HomeID {method} /{port_name} failed: device busy (429)") from e
            if e.code in (404, 501):
                return None
            raise ConnectionError(f"HomeID {method} /{port_name} failed with status {e.code}") from e
        except urllib.error.URLError as e:
            raise ConnectionError(f"HomeID {method} /{port_name} failed: {e.reason}") from e

    def connect(self, deadline: Optional[float] = None):
        """Validate reachability and fetch an encryption key when credentials allow it."""
        info = self.get_device_info(deadline)
        if info is None:
            status = self._request("GET", HOMEID_PORT_STATUS, deadline=deadline)
            if status is None:
                raise ConnectionError("HomeID device did not respond on device or status endpoints")
        if not self.encryption_key and self.client_id and self.client_secret:
            self.exchange_encryption_key(deadline)

    def exchange_encryption_key(self, deadline: Optional[float] = None) -> Optional[str]:
        result = self._request("GET", HOMEID_PORT_SECURITY, product_id=0, deadline=deadline)
        if not result:
            return None
        key = result.get("raw") or result.get("key")
        if key:
            self.encryption_key = str(key).strip()
            return self.encryption_key
        return None

    def get_device_info(self, deadline: Optional[float] = None) -> Optional[Dict[str, Any]]:
        return (
            self._request("GET", HOMEID_PORT_DEVICE, product_id=1, deadline=deadline)
            or self._request("GET", HOMEID_PORT_DEVICE, product_id=0, deadline=deadline)
        )

    def get_status(self) -> Dict[str, Any]:
        merged: Dict[str, Any] = {}
        got_data = False
        for port_name in (HOMEID_PORT_STATUS, HOMEID_PORT_AIR, HOMEID_PORT_FLTSTS):
            result = self._request("GET", port_name)
            if result:
                got_data = True
                merged.update(result)
        firmware = self._request("GET", HOMEID_PORT_FIRMWARE, product_id=0)
        if firmware:
            merged["firmware"] = firmware
        if not got_data:
            raise ConnectionError("HomeID status polling returned no status, air, or filter data")
        return merged

    def set_values(self, values: Dict[str, Any], deadline: Optional[float] = None):
        result = self._request("PUT", HOMEID_PORT_STATUS, values, deadline=deadline)
        if result is None:
            raise ConnectionError("HomeID control request returned no response")

    def probe(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "scheme": "https" if self.use_https else "http",
            "reachable": False,
            "endpoints": {},
        }
        for product_id in (1, 0):
            for port_name in (HOMEID_PORT_DEVICE, HOMEID_PORT_STATUS):
                url = self._url(port_name, product_id)
                request = urllib.request.Request(url, method="GET", headers={"Content-Type": "application/json"})
                try:
                    with _urlopen(request, timeout=5, context=self._ssl_context) as response:
                        result["reachable"] = True
                        result["endpoints"][f"{product_id}/{port_name}"] = response.status
                except urllib.error.HTTPError as e:
                    result["reachable"] = True
                    result["endpoints"][f"{product_id}/{port_name}"] = e.code
                except urllib.error.URLError:
                    result["endpoints"][f"{product_id}/{port_name}"] = None
        return result


class AirPlusCloudClient:
    """MQTT-over-WSS client for Philips Air+ cloud devices (AWS IoT)."""

    def __init__(self, device_uuid: str, token_file: str):
        if _paho_mqtt is None:
            raise ImportError(
                "paho-mqtt is required for airplus-cloud protocol. "
                "The bundled copy in vendor/ is missing; reinstall the plugin."
            )
        self._uuid = device_uuid
        self._device_id = f"da-{device_uuid}" if not device_uuid.startswith("da-") else device_uuid
        self._token_file = token_file
        self._tokens: Dict[str, Any] = {}
        self._mqtt: Optional[_paho_mqtt.Client] = None
        self._connected = False
        import queue as _queue_module
        import threading
        self._state_queue: _queue_module.Queue = _queue_module.Queue()
        self._ready = threading.Event()
        self._token_write_lock = threading.Lock()
        # Guards self._tokens: the Paho network thread (reconnect handshakes)
        # and asyncio worker threads (commands) both refresh and persist it.
        # Re-entrant because _ensure_token -> _refresh_token -> _save_tokens.
        self._token_lock = threading.RLock()
        self._model_id: Optional[str] = None
        # time.monotonic() of the last malformed-message log (rate limiting).
        self._last_message_error_log: Optional[float] = None

    def _load_tokens(self):
        with open(self._token_file) as f:
            tokens = json.load(f)
        with self._token_lock:
            self._tokens = tokens

    def _save_tokens(self):
        # Hold the token lock for the whole write so an older snapshot can
        # never replace a newer (rotated) refresh token on disk.
        with self._token_lock, self._token_write_lock:
            snapshot = dict(self._tokens)
            token_dir = os.path.dirname(self._token_file) or "."
            token_name = os.path.basename(self._token_file)
            tmp = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    dir=token_dir,
                    prefix=f".{token_name}.",
                    suffix=".tmp",
                    delete=False,
                ) as f:
                    tmp = f.name
                    json.dump(snapshot, f, indent=2)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self._token_file)
                tmp = None
                os.chmod(self._token_file, 0o600)
            finally:
                if tmp is not None:
                    try:
                        os.unlink(tmp)
                    except FileNotFoundError:
                        pass

    def _fetch_model_id(self) -> Optional[str]:
        cached = self._tokens.get("model_id")
        if cached:
            return str(cached)

        try:
            response = self._api_get("/da/user/self/device")
        except Exception as error:
            _emit({
                "type": "warning",
                "event": "airplus_model_lookup_failed",
                "message": "Air+ model lookup failed "
                           f"({type(error).__name__}); model remains unknown",
            })
            return None

        if isinstance(response, list):
            devices = response
        elif isinstance(response, dict):
            data = response.get("data")
            if isinstance(data, dict):
                data = data.get("items")

            devices = (
                response.get("devices")
                or data
                or response.get("items")
                or []
            )
        else:
            devices = []

        wanted_uuid = str(self._uuid).removeprefix("da-")

        for device in devices:
            if not isinstance(device, dict):
                continue

            device_uuid = (
                device.get("uuid")
                or device.get("id")
                or ""
            )

            if str(device_uuid).removeprefix("da-") != wanted_uuid:
                continue

            # "ctn" (commercial type number, e.g. "AC1715/11") is what the
            # live API actually returns; the others are kept as fallbacks.
            model_id = (
                device.get("ctn")
                or device.get("modelId")
                or device.get("type")
                or device.get("deviceType")
            )

            if model_id:
                with self._token_lock:
                    self._tokens["model_id"] = str(model_id)
                    self._save_tokens()
                return str(model_id)

        return None

    def get_model_id(self) -> Optional[str]:
        return self._model_id

    def ensure_model_id(self) -> Optional[str]:
        """Return the model id, retrying the fetch if it is still unknown.

        connect() fetches the model id once; if that attempt failed (e.g.
        a transient API error) the model stays None for the whole session
        and model-specific commands would silently take the wrong path.
        Commands call this so an AC1715 recovers its mapping as soon as
        the API is reachable again.
        """
        if self._model_id is None:
            self._model_id = self._fetch_model_id()
        return self._model_id

    def _api_get(self, path: str) -> Dict[str, Any]:
        self._ensure_token()
        with self._token_lock:
            access_token = self._tokens["access_token"]
        req = urllib.request.Request(
            f"{_AIRPLUS_API_BASE}{path}",
            headers={
                "Authorization": f"Bearer {access_token}",
                "User-Agent": _AIRPLUS_USER_AGENT,
                "Accept": "application/json",
            },
        )
        with _urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def _refresh_token(self):
        import urllib.parse
        # Held across the request so concurrent callers don't both spend the
        # same (rotating) refresh token.
        with self._token_lock:
            data = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "refresh_token": self._tokens["refresh_token"],
                "client_id": self._tokens.get("client_id", _AIRPLUS_CLIENT_ID),
            }).encode()
            req = urllib.request.Request(
                _AIRPLUS_OIDC_TOKEN_URL,
                data=data,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": _AIRPLUS_USER_AGENT,
                    "Accept": "application/json",
                },
                method="POST",
            )
            with _urlopen(req, timeout=10) as r:
                resp = json.loads(r.read())
            self._tokens["access_token"] = resp["access_token"]
            if "refresh_token" in resp:
                self._tokens["refresh_token"] = resp["refresh_token"]
            if resp.get("id_token"):
                self._tokens["id_token"] = resp["id_token"]
            self._tokens["expires_at"] = time.time() + resp.get("expires_in", 3600)
            self._save_tokens()

    def _ensure_token(self):
        with self._token_lock:
            expires_at = self._tokens.get("expires_at", 0)
            if time.time() + 300 > expires_at:  # refresh 5 minutes early
                self._refresh_token()

    def _fetch_signature(self) -> str:
        try:
            return self._api_get("/da/user/self/signature")["signature"]
        except urllib.error.HTTPError as e:
            # Only an auth rejection warrants a refresh; network/DNS/5xx
            # errors would otherwise hit the OIDC endpoint on every reconnect.
            if e.code != 401:
                raise
            e.close()
            self._refresh_token()
            return self._api_get("/da/user/self/signature")["signature"]

    def _fetch_mqtt_user_id(self) -> str:
        cached = self._tokens.get("mqtt_user_id")
        if cached:
            return cached

        for attempt in range(2):
            id_token = self._tokens.get("id_token")
            if not id_token:
                raise RuntimeError(
                    "Token file has no id_token; rerun scripts/airplus_setup.py"
                )

            req = urllib.request.Request(
                f"{_AIRPLUS_API_BASE}/da/user/self/get-id",
                data=json.dumps({"idToken": id_token}).encode(),
                headers={
                    "Authorization": f"Bearer {self._tokens['access_token']}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": _AIRPLUS_USER_AGENT,
                },
                method="POST",
            )

            try:
                with _urlopen(req, timeout=10) as r:
                    result = json.loads(r.read())
                break
            except urllib.error.HTTPError as e:
                e.close()
                if e.code == 401 and attempt == 0:
                    previous_id_token = id_token
                    self._refresh_token()
                    if self._tokens.get("id_token") == previous_id_token:
                        raise RuntimeError(
                            "Air+ id_token is expired and was not renewed on refresh; "
                            "rerun scripts/airplus_setup.py"
                        ) from e
                    continue
                raise ConnectionError(
                    f"MQTT get-id failed: HTTP {e.code}; upstream response omitted"
                ) from e

        user_id = result.get("userId")
        if not user_id:
            raise RuntimeError("MQTT get-id returned no userId")

        with self._token_lock:
            self._tokens["mqtt_user_id"] = user_id
            self._save_tokens()
        return user_id

    def connect(self):
        self._load_tokens()
        self._ensure_token()

        mqtt_user_id = self._fetch_mqtt_user_id()
        self._model_id = self._fetch_model_id()

        # Philips APK format: {userId}_{UUID}
        client_id = f"{mqtt_user_id}_{uuid.uuid4()}"

        client = _paho_mqtt.Client(
            client_id=client_id,
            transport="websockets",
        )

        client.tls_set_context(ssl.create_default_context())

        def _apply_ws_headers(default_headers):
            # Runs on every WebSocket handshake, including Paho's
            # automatic reconnects.  Tokens expire hourly and AWS IoT
            # drops the connection when they do, so each handshake must
            # carry a currently-valid access token and a fresh
            # signature — a snapshot taken at connect() time would make
            # every reconnect attempt fail with a stale token.
            try:
                self._ensure_token()
                signature = self._fetch_signature()
            except Exception as e:
                error_detail = type(e).__name__
                if isinstance(e, urllib.error.HTTPError):
                    error_detail += f" (HTTP {e.code})"
                _emit({
                    "type": "log",
                    "event": "mqtt_auth_error",
                    "message": f"Failed to refresh MQTT credentials: {error_detail}; "
                               "upstream response omitted",
                })
                # Paho's reconnect loop only survives OSError; anything
                # else would kill the network thread and end reconnects.
                raise ConnectionError(
                    f"MQTT credential refresh failed: {error_detail}"
                ) from e
            # Match Philips app: don't send Paho's default Origin header.
            default_headers.pop("Origin", None)
            default_headers.update({
                "x-amz-customauthorizer-name": "CustomAuthorizer",
                "x-amz-customauthorizer-signature": signature,
                "tenant": "da",
                "token-header": f"Bearer {self._tokens['access_token']}",
                "content-type": "application/json",
            })
            return default_headers

        client.ws_set_options(
            path=_AIRPLUS_MQTT_PATH,
            headers=_apply_ws_headers,
        )

        client.on_connect = self._on_connect
        client.on_message = self._on_message
        client.on_disconnect = self._on_disconnect

        self._ready.clear()
        self._connect_rc = None

        client.connect(
            _AIRPLUS_MQTT_HOST,
            _AIRPLUS_MQTT_PORT,
            keepalive=60,
        )

        client.loop_start()
        self._mqtt = client

        if not self._ready.wait(timeout=15):
            raise ConnectionError(
                "MQTT connection timed out before CONNACK"
            )

        if not self._connected:
            raise ConnectionError(
                f"MQTT connection rejected (CONNACK rc={self._connect_rc})"
            )

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        self._connect_rc = rc

        _emit({
            "type": "log",
            "event": "mqtt_connack",
            "message": f"MQTT CONNACK rc={rc}",
        })

        if rc == 0:
            self._connected = True

            inbound = f"da_ctrl/{self._device_id}/from_ncp"
            client.subscribe(inbound, qos=0)

            client.publish(
                f"da_ctrl/{self._device_id}/to_ncp",
                '{"cn":"getPort","data":{"portName":"Status"}}',
                qos=0,
            )
        else:
            self._connected = False

        self._ready.set()

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload.decode())
            payload = data.get("data", {})
            if isinstance(payload, dict):
                props = payload.get("properties", {})
                port = payload.get("portName", "")
                if port == "Status" and props:
                    self._state_queue.put(dict(props))
        except Exception as e:
            self._log_message_error(e)

    # At most one malformed-message log per this many seconds.
    _MESSAGE_ERROR_LOG_SECONDS = 60

    def _log_message_error(self, error: Exception) -> None:
        """Log an unparseable MQTT message without flooding or leaking it.

        Only the exception type is reported: the payload and exception text
        can carry device or account data.
        """
        now = time.monotonic()
        last = self._last_message_error_log
        if last is not None and now - last < self._MESSAGE_ERROR_LOG_SECONDS:
            return
        self._last_message_error_log = now
        _emit({
            "type": "log",
            "event": "mqtt_message_error",
            "message": f"Ignored an Air+ MQTT message that could not be processed "
                       f"({type(error).__name__})",
        })

    def _on_disconnect(self, client, userdata, rc, properties=None):
        self._connected = False
        _emit({
            "type": "log",
            "event": "mqtt_disconnect",
            "message": f"MQTT disconnected (rc={rc}); Paho will reconnect "
                       "with refreshed credentials",
        })

    def get_status_queue(self):
        return self._state_queue

    def set_values(self, values: Dict[str, Any], deadline: Optional[float] = None):
        if not self._mqtt or not self._connected:
            # Raising (rather than returning) lets the daemon report
            # success:false, so HomeKit shows the failure instead of a
            # phantom success while the connection is down.
            raise ConnectionError("MQTT not connected")

        # mode dcodes, the light property key, and the control envelope all
        # depend on the model — recover it if connect()'s fetch failed.
        self.ensure_model_id()
        # The model lookup can be slow; publish nothing once the deadline passes.
        _socket_timeout(deadline)

        control_topic = f"da_ctrl/{self._device_id}/to_ncp"
        shadow_topic = (
            f"$aws/things/{self._device_id}/shadow/update"
        )

        props: Dict[str, Any] = {}

        for key, val in values.items():
            if key == "power":
                shadow = json.dumps({
                    "state": {
                        "desired": {
                            "powerOn": bool(val),
                        },
                    },
                })
                self._mqtt.publish(
                    shadow_topic,
                    shadow,
                    qos=0,
                )

            elif key == "mode" and isinstance(val, str):
                code = _airplus_mode_to_dcode(
                    val,
                    self._model_id,
                )
                if code is not None:
                    props["D0310C"] = code

            elif key == "light_level":
                light_key = _airplus_light_key(
                    self._model_id,
                )

                if _is_ac1715_model(self._model_id):
                    props[light_key] = (
                        100 if int(val) > 0 else 0
                    )
                else:
                    props[light_key] = int(val)

            elif key == "child_lock":
                props["D03103"] = 1 if val else 0

        if props:
            command, qos = _airplus_control_message(
                props,
                self._model_id,
            )
            self._mqtt.publish(
                control_topic,
                command,
                qos=qos,
            )

    def disconnect(self):
        if self._mqtt:
            self._mqtt.loop_stop()
            self._mqtt.disconnect()
            self._mqtt = None


class _ObserveStale(Exception):
    """The CoAP observation has been silent for longer than the idle limit."""


class ObserveDaemon:
    """Daemon using CoAP Observe for push updates from device."""

    def __init__(self, host: str, port: int = 5683):
        self.host = host
        self.port = port
        self._client: Optional[Client] = None
        self._connected = False
        self._observing = False
        self._cached_state: Optional[Dict[str, Any]] = None
        self._last_update: float = 0
        self._shutdown_event = asyncio.Event()
        self._observe_task: Optional[asyncio.Task] = None
        self._supervisor_task: Optional[asyncio.Task] = None
        # Serialises client creation between the observe loop and commands.
        self._connect_lock = asyncio.Lock()

    # Back-off after a failed observation before reconnecting.
    _OBSERVE_RETRY_SECONDS = 5
    # A device that reboots or forgets its observers just goes quiet, with
    # no error; resubscribe if no notification arrives for this long.
    _OBSERVE_IDLE_SECONDS = 600
    # How often to restart a dead observe task when no commands arrive.
    _SUPERVISE_SECONDS = 30

    async def connect(self) -> bool:
        """Connect to the device.

        Never touches the observe task: commands call this too, and
        cancelling the observe task from the command path used to kill it
        for good.
        """
        _require_coap()
        async with self._connect_lock:
            if self._client and self._connected:
                return True
            if self._client:
                await self._shutdown_client(self._client)
                self._client = None
            try:
                self._client = await Client.create(self.host, self.port)
                self._connected = True
                return True
            except Exception as e:
                self._client = None
                self._connected = False
                raise ConnectionError(f"Failed to connect: {e}")

    @staticmethod
    async def _shutdown_client(client) -> None:
        try:
            await client.shutdown()
        except Exception:
            pass

    async def _drop_client(self, client) -> None:
        """Close ``client`` if it is still current, leaving the observe task alone.

        If a command has already replaced it with a fresh connection, that
        connection is kept.
        """
        async with self._connect_lock:
            if client is None or client is not self._client:
                return
            self._client = None
            self._connected = False
        await self._shutdown_client(client)

    def _ensure_observe_task(self) -> None:
        """(Re)start the observe task if it is not running."""
        if self._shutdown_event.is_set():
            return
        task = self._observe_task
        if task is not None and not task.done():
            return
        if task is not None:
            error = None if task.cancelled() else task.exception()
            self._log("observe_restart", f"Observe task had stopped ({error!r}); restarting")
        self._observe_task = asyncio.create_task(self._observe_loop())

    async def _supervise_observe(self):
        """Restart a dead observe task even when no commands are arriving."""
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(), timeout=self._SUPERVISE_SECONDS
                )
            except asyncio.TimeoutError:
                self._ensure_observe_task()

    async def disconnect(self):
        """Disconnect from the device and stop observing (shutdown only)."""
        self._connected = False
        self._observing = False
        for name in ("_supervisor_task", "_observe_task"):
            task = getattr(self, name)
            setattr(self, name, None)
            if task and task is not asyncio.current_task():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        client, self._client = self._client, None
        if client:
            await self._shutdown_client(client)

    async def _observe_loop(self):
        """Background task that receives observe notifications."""
        while not self._shutdown_event.is_set():
            client = None
            try:
                if not self._connected:
                    await self.connect()
                client = self._client
                self._observing = True
                self._log("observe", "Starting observation subscription")
                idle_seconds = self._OBSERVE_IDLE_SECONDS
                loop = asyncio.get_running_loop()
                try:
                    # Re-armed on every notification, so it only fires when the
                    # device has gone quiet for idle_seconds.
                    async with asyncio.timeout(idle_seconds) as idle:
                        async for status in client.observe_status():
                            idle.reschedule(loop.time() + idle_seconds)
                            if self._shutdown_event.is_set():
                                break
                            self._cached_state = status
                            self._last_update = time.time()
                            sensors = parse_status(status, protocol="coap")
                            _emit({
                                "type": "update",
                                "data": sensors,
                                "timestamp": self._last_update
                            })
                except TimeoutError:
                    if not idle.expired():
                        raise
                    raise _ObserveStale(
                        f"No observe notification for {idle_seconds}s; resubscribing"
                    ) from None
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._observing = False
                if isinstance(e, _ObserveStale):
                    self._log("observe_stale", str(e))
                else:
                    self._log("observe_error", f"Observation failed: {e}")
                # Close the failed client without cancelling this task.
                await self._drop_client(client)
                if not self._shutdown_event.is_set():
                    await asyncio.sleep(self._OBSERVE_RETRY_SECONDS)
        self._observing = False

    def _log(self, event: str, message: str):
        """Send log message to JS."""
        _emit({
            "type": "log",
            "event": event,
            "message": message
        })

    async def start(self):
        """Start the daemon."""
        try:
            await self.connect()
            _emit({
                "type": "ready",
                "connected": True,
                "host": self.host
            })
        except Exception as e:
            _emit({
                "type": "ready",
                "connected": False,
                "host": self.host,
                "error": str(e)
            })
        self._ensure_observe_task()
        self._supervisor_task = asyncio.create_task(self._supervise_observe())
        await self._process_commands()
        await self.disconnect()
        _emit({"type": "shutdown"})

    async def _process_commands(self):
        """Process commands from stdin."""
        try:
            loop = asyncio.get_running_loop()
            reader = asyncio.StreamReader()
            reader_protocol = asyncio.StreamReaderProtocol(reader)
            await loop.connect_read_pipe(lambda: reader_protocol, sys.stdin)

            while not self._shutdown_event.is_set():
                try:
                    line_task = asyncio.create_task(reader.readline())
                    shutdown_task = asyncio.create_task(self._shutdown_event.wait())
                    done, pending = await asyncio.wait(
                        [line_task, shutdown_task],
                        return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in pending:
                        task.cancel()
                    if self._shutdown_event.is_set():
                        break
                    line = line_task.result()
                    if not line:
                        break
                    line = line.decode('utf-8').strip()
                    if not line:
                        continue
                    try:
                        request = json.loads(line)
                        await self._handle_request(request)
                    except json.JSONDecodeError as e:
                        _emit({
                            "success": False,
                            "error": f"Invalid JSON: {e}"
                        })
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    _emit({
                        "type": "error",
                        "error": str(e)
                    })
        finally:
            # stdin EOF means the parent has gone: stop the observe loop too.
            self._shutdown_event.set()

    async def _handle_request(self, request: dict):
        """Handle a single request from stdin."""
        request_id = request.get("id")
        cmd = request.get("cmd", "")
        args = request.get("args", [])
        # Any command (including the periodic ping) revives a dead observe task.
        self._ensure_observe_task()
        budget = _command_budget(request)
        if budget is None:
            _emit({"id": request_id, "success": False, "error": EXPIRED_COMMAND_ERROR})
            return
        try:
            result = await _run_within(self._execute_command(cmd, args), budget)
            _emit({
                "id": request_id,
                "success": True,
                "data": result
            })
        except Exception as e:
            _emit({
                "id": request_id,
                "success": False,
                "error": str(e)
            })

    async def _execute_command(self, cmd: str, args: list) -> Any:
        """Execute a command."""
        if cmd == "sensors":
            if self._cached_state:
                return parse_status(self._cached_state, protocol="coap")
            for _ in range(50):
                if self._cached_state:
                    return parse_status(self._cached_state, protocol="coap")
                await asyncio.sleep(0.1)
            raise Exception("No state available yet - waiting for device")
        elif cmd == "status":
            if self._cached_state:
                return self._cached_state
            raise Exception("No state available yet")
        elif cmd == "power":
            if args:
                on = str(args[0]).lower() in ["on", "1", "true"]
                await self._send_control(PARAM_POWER, 1 if on else 0)
                return {"power": on}
            elif self._cached_state:
                return {"power": bool(self._cached_state.get(PARAM_POWER, 0))}
            raise Exception("No state available")
        elif cmd == "mode":
            if args:
                mode = str(args[0]).lower()
                profile = self._profile()
                if profile:
                    values = _coap_profile_mode_values(mode, profile)
                    if len(values) == 1:
                        await self._send_control(*next(iter(values.items())))
                    else:
                        await self._send_controls(values)
                    return {"mode": mode}
                if mode not in MODE_VALUES:
                    raise ValueError(f"Invalid mode: {mode}")
                await self._send_control(PARAM_MODE, MODE_VALUES[mode])
                return {"mode": mode}
            elif self._cached_state:
                return {"mode": _normalise_mode(self._cached_state, protocol="coap")[1]}
            raise Exception("No state available")
        elif cmd == "light":
            profile = self._profile()
            light_key = _coap_light_key(self._cached_state or {}, profile)
            if args:
                level = int(args[0])
                if not (0 <= level <= 255):
                    raise ValueError(f"Light level must be 0-255, got {level}")
                on_off = light_key != PARAM_LIGHT and profile["light"][1] == "onoff"
                if level == 0:
                    device_value = LIGHT_OFF
                elif on_off:
                    device_value = 100
                elif level <= 50 or level == 115:
                    device_value = LIGHT_DIM
                else:
                    device_value = LIGHT_BRIGHT
                await self._send_control(light_key, device_value)
                return {"light": device_value}
            elif self._cached_state:
                return {"light": self._cached_state.get(light_key, 0)}
            raise Exception("No state available")
        elif cmd == "childlock":
            if args:
                enabled = str(args[0]).lower() in ["on", "1", "true", "enabled"]
                await self._send_control(PARAM_CHILD_LOCK, 1 if enabled else 0)
                return {"child_lock": enabled}
            elif self._cached_state:
                return {"child_lock": bool(self._cached_state.get(PARAM_CHILD_LOCK, 0))}
            raise Exception("No state available")
        elif cmd == "ping":
            return {
                "connected": self._connected,
                "observing": self._observing,
                "has_state": self._cached_state is not None,
                "last_update": self._last_update
            }
        else:
            raise ValueError(f"Unknown command: {cmd}")

    async def _send_control(self, key: str, value: int):
        """Send a control command to the device."""
        if not self._connected or not self._client:
            await self.connect()
        result = await self._client.set_control_value(key, value)
        if not result:
            raise Exception(f"Failed to set {key}={value}")

    async def _send_controls(self, values: Dict[str, int]):
        """Send several control values in one CoAP request."""
        if not self._connected or not self._client:
            await self.connect()
        if not await self._client.set_control_values(data=values):
            raise Exception(f"Failed to set {values}")

    def _profile(self) -> Optional[Dict[str, Any]]:
        """Model profile from the model id in the last reported status."""
        return _coap_profile((self._cached_state or {}).get(PARAM_MODEL_ID))

    def shutdown(self):
        """Signal shutdown."""
        self._shutdown_event.set()


class HTTPPollingDaemon:
    """Daemon using HTTP polling for devices without CoAP support."""

    POLL_INTERVAL = 10

    def __init__(self, host: str, port: int = 80):
        self.host = host
        self.port = port
        self._client = PhilipsAirHTTPClient(host, port)
        self._connected = False
        self._cached_state: Optional[Dict[str, Any]] = None
        self._last_update: float = 0
        self._shutdown_event = asyncio.Event()
        self._poll_task: Optional[asyncio.Task] = None
        # time.monotonic() deadline of the command being handled.
        self._command_deadline: Optional[float] = None

    async def connect(self) -> bool:
        await asyncio.to_thread(self._client.connect)
        self._connected = True
        return True

    def _log(self, event: str, message: str):
        """Send log message to JS."""
        _emit({
            "type": "log",
            "event": event,
            "message": message
        })

    async def start(self):
        """Start the daemon."""
        try:
            await self.connect()
            _emit({
                "type": "ready",
                "connected": True,
                "host": self.host
            })
        except Exception as e:
            self._connected = False
            _emit({
                "type": "ready",
                "connected": False,
                "host": self.host,
                "error": str(e)
            })

        self._poll_task = asyncio.create_task(self._poll_loop())
        await self._process_commands()
        await self.disconnect()
        _emit({"type": "shutdown"})

    async def disconnect(self):
        self._connected = False
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

    async def _poll_loop(self):
        while not self._shutdown_event.is_set():
            try:
                if not self._connected:
                    await self.connect()
                state = await asyncio.to_thread(self._client.get_status)
                self._cached_state = state
                self._last_update = time.time()
                _emit({
                    "type": "update",
                    "data": parse_status(state),
                    "timestamp": self._last_update
                })
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._connected = False
                self._log("poll_error", f"HTTP poll failed: {e}")
                if not self._shutdown_event.is_set():
                    await asyncio.sleep(5)

            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=self.POLL_INTERVAL)
            except asyncio.TimeoutError:
                pass

    async def _process_commands(self):
        """Process commands from stdin."""
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        reader_protocol = asyncio.StreamReaderProtocol(reader)
        await loop.connect_read_pipe(lambda: reader_protocol, sys.stdin)

        while not self._shutdown_event.is_set():
            try:
                line_task = asyncio.create_task(reader.readline())
                shutdown_task = asyncio.create_task(self._shutdown_event.wait())
                done, pending = await asyncio.wait(
                    [line_task, shutdown_task],
                    return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                if self._shutdown_event.is_set():
                    break
                line = line_task.result()
                if not line:
                    break
                line = line.decode('utf-8').strip()
                if not line:
                    continue
                try:
                    request = json.loads(line)
                    await self._handle_request(request)
                except json.JSONDecodeError as e:
                    _emit({
                        "success": False,
                        "error": f"Invalid JSON: {e}"
                    })
            except asyncio.CancelledError:
                break
            except Exception as e:
                _emit({
                    "type": "error",
                    "error": str(e)
                })

    async def _handle_request(self, request: dict):
        request_id = request.get("id")
        cmd = request.get("cmd", "")
        args = request.get("args", [])
        budget = _command_budget(request)
        if budget is None:
            _emit({"id": request_id, "success": False, "error": EXPIRED_COMMAND_ERROR})
            return
        # Device requests run in worker threads, which the timeout below
        # cannot cancel; _send_control hands them this deadline instead.
        self._command_deadline = time.monotonic() + budget
        try:
            result = await _run_within(self._execute_command(cmd, args), budget)
            _emit({
                "id": request_id,
                "success": True,
                "data": result
            })
        except Exception as e:
            _emit({
                "id": request_id,
                "success": False,
                "error": str(e)
            })

    async def _execute_command(self, cmd: str, args: list) -> Any:
        if cmd == "sensors":
            if self._cached_state:
                return parse_status(self._cached_state)
            for _ in range(50):
                if self._cached_state:
                    return parse_status(self._cached_state)
                await asyncio.sleep(0.1)
            raise Exception("No state available yet - waiting for device")
        elif cmd == "status":
            if self._cached_state:
                return self._cached_state
            raise Exception("No state available yet")
        elif cmd == "power":
            if args:
                on = str(args[0]).lower() in ["on", "1", "true"]
                await self._send_control({"pwr": "1" if on else "0"})
                return {"power": on}
            elif self._cached_state:
                return {"power": parse_status(self._cached_state)["power"]}
            raise Exception("No state available")
        elif cmd == "mode":
            if args:
                mode = str(args[0]).lower()
                if mode not in HTTP_MODE_VALUES:
                    raise ValueError(f"Invalid mode: {mode}")
                await self._send_control(HTTP_MODE_VALUES[mode])
                return {"mode": mode}
            elif self._cached_state:
                return {"mode": parse_status(self._cached_state)["mode_name"]}
            raise Exception("No state available")
        elif cmd == "light":
            if args:
                level = int(args[0])
                if not (0 <= level <= 255):
                    raise ValueError(f"Light level must be 0-255, got {level}")
                if level == 0:
                    device_value = "0"
                    normalised = LIGHT_OFF
                elif level <= 50 or level == LIGHT_DIM:
                    device_value = "50"
                    normalised = LIGHT_DIM
                else:
                    device_value = "100"
                    normalised = LIGHT_BRIGHT
                await self._send_control({"aqil": device_value})
                return {"light": normalised}
            elif self._cached_state:
                return {"light": parse_status(self._cached_state)["light_level"]}
            raise Exception("No state available")
        elif cmd == "childlock":
            if args:
                enabled = str(args[0]).lower() in ["on", "1", "true", "enabled"]
                await self._send_control({"cl": "1" if enabled else "0"})
                return {"child_lock": enabled}
            elif self._cached_state:
                return {"child_lock": parse_status(self._cached_state)["child_lock"]}
            raise Exception("No state available")
        elif cmd == "ping":
            return {
                "connected": self._connected,
                "observing": False,
                "has_state": self._cached_state is not None,
                "last_update": self._last_update
            }
        else:
            raise ValueError(f"Unknown command: {cmd}")

    async def _send_control(self, values: Dict[str, Any]):
        deadline = self._command_deadline
        if not self._connected:
            await asyncio.to_thread(self._client.connect, deadline)
            self._connected = True
        await asyncio.to_thread(self._client.set_values, values, deadline)
        if self._cached_state:
            self._cached_state.update(values)

    def shutdown(self):
        self._shutdown_event.set()


class HomeIDHTTPPollingDaemon(HTTPPollingDaemon):
    """Daemon using HomeID local HTTP/HTTPS polling."""

    def __init__(
        self,
        host: str,
        use_https: bool = False,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        encryption_key: Optional[str] = None,
    ):
        self.host = host
        self.port = 443 if use_https else 80
        self._client = PhilipsHomeIDHTTPClient(
            host,
            use_https=use_https,
            client_id=client_id,
            client_secret=client_secret,
            encryption_key=encryption_key,
        )
        self._connected = False
        self._cached_state: Optional[Dict[str, Any]] = None
        self._last_update: float = 0
        self._shutdown_event = asyncio.Event()
        self._poll_task: Optional[asyncio.Task] = None
        # time.monotonic() deadline of the command being handled.
        self._command_deadline: Optional[float] = None

    async def _execute_command(self, cmd: str, args: list) -> Any:
        if cmd == "sensors":
            if self._cached_state:
                return parse_status(self._cached_state)
            for _ in range(50):
                if self._cached_state:
                    return parse_status(self._cached_state)
                await asyncio.sleep(0.1)
            raise Exception("No state available yet - waiting for device")
        elif cmd == "status":
            if self._cached_state:
                return self._cached_state
            raise Exception("No state available yet")
        elif cmd == "power":
            if args:
                on = str(args[0]).lower() in ["on", "1", "true"]
                await self._send_control({"pwr": "1" if on else "0"})
                return {"power": on}
            elif self._cached_state:
                return {"power": parse_status(self._cached_state)["power"]}
            raise Exception("No state available")
        elif cmd == "mode":
            if args:
                mode = str(args[0]).lower()
                if mode not in HTTP_MODE_VALUES:
                    raise ValueError(f"Invalid mode: {mode}")
                await self._send_control(HTTP_MODE_VALUES[mode])
                return {"mode": mode}
            elif self._cached_state:
                return {"mode": parse_status(self._cached_state)["mode_name"]}
            raise Exception("No state available")
        elif cmd == "light":
            if args:
                level = int(args[0])
                if not (0 <= level <= 255):
                    raise ValueError(f"Light level must be 0-255, got {level}")
                if level == 0:
                    device_value = "0"
                    normalised = LIGHT_OFF
                elif level <= 50 or level == LIGHT_DIM:
                    device_value = "50"
                    normalised = LIGHT_DIM
                else:
                    device_value = "100"
                    normalised = LIGHT_BRIGHT
                await self._send_control({"aqil": device_value})
                return {"light": normalised}
            elif self._cached_state:
                return {"light": parse_status(self._cached_state)["light_level"]}
            raise Exception("No state available")
        elif cmd == "childlock":
            if args:
                enabled = str(args[0]).lower() in ["on", "1", "true", "enabled"]
                await self._send_control({"cl": enabled})
                return {"child_lock": enabled}
            elif self._cached_state:
                return {"child_lock": parse_status(self._cached_state)["child_lock"]}
            raise Exception("No state available")
        elif cmd == "ping":
            return {
                "connected": self._connected,
                "observing": False,
                "has_state": self._cached_state is not None,
                "last_update": self._last_update
            }
        else:
            raise ValueError(f"Unknown command: {cmd}")


class AirPlusCloudDaemon:
    """Daemon using Philips Air+ MQTT-over-WSS cloud API."""

    def __init__(self, device_uuid: str, token_file: str):
        self._uuid = device_uuid
        self._token_file = token_file
        self._client: Optional[AirPlusCloudClient] = None
        self._shutdown_event = asyncio.Event()
        # time.monotonic() deadline of the command being handled.
        self._command_deadline: Optional[float] = None

    def shutdown(self):
        self._shutdown_event.set()

    def _log(self, event: str, message: str):
        _emit({
            "type": "log",
            "event": event,
            "message": message,
        })

    async def start(self):
        try:
            self._client = AirPlusCloudClient(self._uuid, self._token_file)
            await asyncio.to_thread(self._client.connect)
            _emit({
                "type": "ready",
                "connected": True,
                "host": "cloud",
                "model_id": self._client.get_model_id(),
            })
        except Exception as e:
            _emit({
                "type": "ready",
                "connected": False,
                "host": "cloud",
                "error": str(e),
            })
            return

        await asyncio.gather(self._state_loop(), self._process_commands())
        if self._client:
            await asyncio.to_thread(self._client.disconnect)
        _emit({"type": "shutdown"})

    # If MQTT stays down this long, reconnecting with refreshed
    # credentials has failed (e.g. revoked refresh token) — exit so the
    # plugin's daemon-restart logic can rebuild everything from scratch.
    _DISCONNECT_EXIT_SECONDS = 300

    async def _state_loop(self):
        import queue as _queue_module
        q = self._client.get_status_queue()
        disconnected_since = None
        while not self._shutdown_event.is_set():
            if self._client._connected:
                disconnected_since = None
            elif disconnected_since is None:
                disconnected_since = time.time()
            elif time.time() - disconnected_since > self._DISCONNECT_EXIT_SECONDS:
                self._log(
                    "mqtt_dead",
                    f"MQTT down for over {self._DISCONNECT_EXIT_SECONDS}s "
                    "and not recovering; exiting for daemon restart",
                )
                self._shutdown_event.set()
                break
            try:
                raw = await asyncio.to_thread(q.get, True, 1.0)
                state = parse_status(
                    raw,
                    model_id=self._client.get_model_id(),
                )
                _emit({
                    "type": "update",
                    "data": state,
                    "model_id": self._client.get_model_id(),
                    "timestamp": time.time(),
                })
            except _queue_module.Empty:
                pass
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._log("state_error", f"State processing error: {e}")
                await asyncio.sleep(0.1)

    async def _process_commands(self):
        """Process commands from stdin — same pattern as HTTPPollingDaemon."""
        try:
            loop = asyncio.get_running_loop()
            reader = asyncio.StreamReader()
            reader_protocol = asyncio.StreamReaderProtocol(reader)
            await loop.connect_read_pipe(lambda: reader_protocol, sys.stdin)

            while not self._shutdown_event.is_set():
                try:
                    line_task = asyncio.create_task(reader.readline())
                    shutdown_task = asyncio.create_task(self._shutdown_event.wait())
                    done, pending = await asyncio.wait(
                        [line_task, shutdown_task],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    if self._shutdown_event.is_set():
                        break
                    line = line_task.result()
                    if not line:
                        break
                    line = line.decode("utf-8").strip()
                    if not line:
                        continue
                    try:
                        request = json.loads(line)
                        await self._handle_request(request)
                    except json.JSONDecodeError as e:
                        _emit({
                            "success": False,
                            "error": f"Invalid JSON: {e}",
                        })
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    _emit({
                        "type": "error",
                        "error": str(e),
                    })
        finally:
            # stdin EOF means the parent has gone: stop _state_loop too, or the
            # process lingers with a live MQTT session.
            self._shutdown_event.set()

    async def _handle_request(self, request: dict):
        request_id = request.get("id")
        cmd = request.get("cmd", "")
        args = request.get("args", [])
        budget = _command_budget(request)
        if budget is None:
            _emit({"id": request_id, "success": False, "error": EXPIRED_COMMAND_ERROR})
            return
        # set_values runs in a worker thread the timeout cannot cancel, so it
        # also gets the deadline and publishes nothing once it has passed.
        self._command_deadline = time.monotonic() + budget
        try:
            result = await _run_within(self._execute_command(cmd, args), budget)
            _emit({
                "id": request_id,
                "success": True,
                "data": result,
            })
        except Exception as e:
            _emit({
                "id": request_id,
                "success": False,
                "error": str(e),
            })

    async def _set_values(self, values: Dict[str, Any]):
        await asyncio.to_thread(self._client.set_values, values, self._command_deadline)

    async def _execute_command(self, cmd: str, args: list) -> Any:
        if cmd == "ping":
            return {
                "connected": self._client._connected if self._client else False,
                "observing": True,
                "has_state": True,
                "last_update": time.time(),
            }
        elif cmd == "power":
            if args:
                on = str(args[0]).lower() in ["on", "1", "true"]
                if self._client:
                    await self._set_values({"power": on})
                return {"power": on}
            raise Exception("No args provided for power command")
        elif cmd == "mode":
            if args:
                mode = str(args[0]).lower()
                model_id = (
                    await asyncio.to_thread(self._client.ensure_model_id)
                    if self._client
                    else None
                )
                if self._client and model_id is None:
                    _emit({
                        "type": "warning",
                        "event": "airplus_model_unknown",
                        "message": "Air+ model is unknown; using the generic "
                                   "mode mapping for this command",
                    })
                if _airplus_mode_to_dcode(mode, model_id) is None:
                    raise ValueError(f"Invalid mode: {mode}")
                if self._client:
                    await self._set_values({"mode": mode})
                return {"mode": mode}
            raise Exception("No args provided for mode command")
        elif cmd == "light":
            if args:
                level = int(args[0])
                if self._client:
                    await self._set_values({"light_level": level})
                return {"light": level}
            raise Exception("No args provided for light command")
        elif cmd == "childlock":
            if args:
                enabled = str(args[0]).lower() in ["on", "1", "true", "enabled"]
                if self._client:
                    await self._set_values({"child_lock": enabled})
                return {"child_lock": enabled}
            raise Exception("No args provided for childlock command")
        else:
            raise ValueError(f"Unknown command: {cmd}")


async def run_daemon(
    host: str,
    protocol: str = "coap",
    use_https: bool = False,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    encryption_key: Optional[str] = None,
):
    """Run the selected daemon protocol."""
    if protocol == "homeid-http":
        daemon = HomeIDHTTPPollingDaemon(
            host,
            use_https=use_https,
            client_id=client_id,
            client_secret=client_secret,
            encryption_key=encryption_key,
        )
    elif protocol == "http":
        daemon = HTTPPollingDaemon(host)
    else:
        daemon = ObserveDaemon(host)
    _install_shutdown_handlers(daemon)
    await daemon.start()


def _install_shutdown_handlers(daemon) -> None:
    """Route SIGINT/SIGTERM to ``daemon.shutdown`` on the running event loop.

    Must be called from inside the loop that will run the daemon: signal
    handlers are registered per event loop, so ones added to a loop that
    never runs are never delivered — and, because installing them still
    replaces the process-default disposition, the signal is swallowed and
    the daemon outlives the parent that tried to stop it.
    """
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, daemon.shutdown)
        except NotImplementedError:
            pass


async def run_airplus_cloud_daemon(device_uuid: str, token_file: str):
    """Run the Air+ cloud daemon with shutdown handlers bound to its own loop."""
    daemon = AirPlusCloudDaemon(device_uuid, token_file)
    _install_shutdown_handlers(daemon)
    await daemon.start()


# ============== CLI Mode ==============

class PhilipsAirPurifier:
    """Simple client for CLI mode."""

    def __init__(self, host: str, port: int = 5683):
        self.host = host
        self.port = port
        self._client: Optional[Client] = None

    async def connect(self):
        _require_coap()
        self._client = await Client.create(self.host, self.port)

    async def disconnect(self):
        if self._client:
            await self._client.shutdown()
            self._client = None

    async def get_sensors(self) -> Dict[str, Any]:
        status = await self._client.get_status()
        return parse_status(status, protocol="coap")

    async def get_status(self) -> Dict[str, Any]:
        return await self._client.get_status()

    async def _set(self, key: str, value: int):
        # set_control_value reports a device rejection by returning False.
        if not await self._client.set_control_value(key, value):
            raise RuntimeError(f"Device rejected {key}={value}")

    async def set_power(self, on: bool):
        await self._set(PARAM_POWER, 1 if on else 0)

    async def set_mode(self, mode: str):
        if mode.lower() not in MODE_VALUES:
            raise ValueError(f"Invalid mode: {mode}")
        await self._set(PARAM_MODE, MODE_VALUES[mode.lower()])

    async def set_light(self, level: int):
        if level == 0:
            value = LIGHT_OFF
        elif level <= 50 or level == 115:
            value = LIGHT_DIM
        else:
            value = LIGHT_BRIGHT
        await self._set(PARAM_LIGHT, value)

    async def set_child_lock(self, enabled: bool):
        await self._set(PARAM_CHILD_LOCK, 1 if enabled else 0)


async def handle_cli_command(host: str, command: str, *args):
    """Handle a single CLI command."""
    purifier = PhilipsAirPurifier(host)
    try:
        await purifier.connect()
        if command == "status":
            result = await purifier.get_status()
            print(json.dumps(result, indent=2))
        elif command == "sensors":
            result = await purifier.get_sensors()
            print(json.dumps(result, indent=2))
        elif command == "power":
            if args:
                on = args[0].lower() in ["on", "1", "true"]
                await purifier.set_power(on)
                print(f"Power set to {'ON' if on else 'OFF'}")
            else:
                sensors = await purifier.get_sensors()
                print(f"Power: {'ON' if sensors['power'] else 'OFF'}")
        elif command == "mode":
            if args:
                await purifier.set_mode(args[0])
                print(f"Mode set to {args[0]}")
            else:
                sensors = await purifier.get_sensors()
                print(f"Mode: {sensors['mode_name']}")
        elif command == "light":
            if args:
                level = int(args[0])
                await purifier.set_light(level)
                print(f"Light level set to {level}")
            else:
                sensors = await purifier.get_sensors()
                print(f"Light level: {sensors['light_level']}")
        elif command == "childlock":
            if args:
                enabled = args[0].lower() in ["on", "1", "true", "enabled"]
                await purifier.set_child_lock(enabled)
                print(f"Child lock {'enabled' if enabled else 'disabled'}")
            else:
                sensors = await purifier.get_sensors()
                print(f"Child lock: {'ON' if sensors['child_lock'] else 'OFF'}")
        else:
            print(f"Unknown command: {command}")
            print("\nAvailable commands:")
            print("  status                         - Get full device status")
            print("  sensors                        - Get all sensor readings")
            print("  power [on|off]                 - Get/set power state")
            print("  mode [auto|sleep|medium|turbo] - Get/set mode")
            print("  light [0|115|123]              - Get/set light (0=off, 115=dim, 123=bright)")
            print("  childlock [on|off]             - Get/set child lock")
            print("\nDaemon mode:")
            print("  --daemon                       - Run as observe daemon")
            return 1
        return 0
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        await purifier.disconnect()


async def handle_homeid_probe(host: str, use_https: bool = False):
    """Probe HomeID local HTTP endpoints without authenticating or changing state."""
    client = PhilipsHomeIDHTTPClient(host, use_https=use_https)
    result = await asyncio.to_thread(client.probe)
    print(json.dumps(result, indent=2))
    return 0 if result.get("reachable") else 1


def main():
    parser = argparse.ArgumentParser(description="Philips Air Purifier API helper")
    parser.add_argument("host")
    parser.add_argument("command", nargs="?", default="sensors")
    parser.add_argument("args", nargs="*")
    parser.add_argument("--daemon", action="store_true", help="run as a Homebridge daemon")
    parser.add_argument(
        "--protocol",
        choices=["coap", "http", "homeid-http", "airplus-cloud"],
        default="coap",
    )
    parser.add_argument("--use-https", action="store_true", help="use HTTPS for HomeID local API")
    parser.add_argument(
        "--device-uuid",
        help="Air+ device UUID (airplus-cloud protocol only)",
    )
    parser.add_argument(
        "--token-file",
        help="Path to token JSON file (airplus-cloud protocol only)",
    )
    parsed = parser.parse_args()

    if parsed.daemon or parsed.command == "--daemon":
        if parsed.protocol == "airplus-cloud":
            if not parsed.device_uuid or not parsed.token_file:
                sys.exit("--device-uuid and --token-file are required for airplus-cloud protocol")
            asyncio.run(run_airplus_cloud_daemon(parsed.device_uuid, parsed.token_file))
        else:
            asyncio.run(run_daemon(
                parsed.host,
                parsed.protocol,
                use_https=parsed.use_https,
                client_id=os.environ.get("PHILIPS_HOMEID_CLIENT_ID"),
                client_secret=os.environ.get("PHILIPS_HOMEID_CLIENT_SECRET"),
                encryption_key=os.environ.get("PHILIPS_HOMEID_ENCRYPTION_KEY"),
            ))
    elif parsed.command == "probe-homeid":
        exit_code = asyncio.run(handle_homeid_probe(parsed.host, parsed.use_https))
        sys.exit(exit_code)
    else:
        exit_code = asyncio.run(handle_cli_command(parsed.host, parsed.command, *parsed.args))
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
