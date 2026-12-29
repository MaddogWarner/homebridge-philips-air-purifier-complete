import asyncio
import json
import logging
import os
import sys

from aioairctrl.coap import aiocoap_monkeypatch  # noqa: F401
from aiocoap import (
    Context,
    GET,
    Message,
    NON,
    POST,
)

from aioairctrl.coap.encryption import EncryptionContext

logger = logging.getLogger(__name__)

# The daemon runs on the system Python, where aiocoap's default transport list
# depends on which optional packages happen to be installed (websockets,
# DTLSSocket, cryptography...). An old system websockets, for example, makes
# context creation fail. Pin the set the v4 isolated venv always got.
CLIENT_TRANSPORTS = ["tcpclient", "tlsclient", "udp6" if sys.platform == "linux" else "simple6"]


class Client:
    STATUS_PATH = "/sys/dev/status"
    CONTROL_PATH = "/sys/dev/control"
    SYNC_PATH = "/sys/dev/sync"
    # NON requests have no aiocoap-level timeout, so a lost reply would block
    # forever. Bound each one-shot request, and bound a whole control call
    # (including retries and resyncs) so it finishes inside the plugin's 15s
    # command timeout even after a reconnect (4s lock wait + 4s connect + 6s).
    REQUEST_TIMEOUT = 4
    # The first status reply gets its own, longer limit: some Wi-Fi modules take
    # about a minute to send it, and re-subscribing early restarts that wait (#71).
    STATUS_TIMEOUT = 120
    CONTROL_DEADLINE = 6

    def __init__(self, host, port=5683):
        self.host = host
        self.port = port
        self._client_context = None
        self._encryption_context = None

    async def _init(self):
        self._client_context = await Context.create_client_context(transports=CLIENT_TRANSPORTS)
        self._encryption_context = EncryptionContext()
        await self._sync()

    @classmethod
    async def create(cls, *args, **kwargs):
        obj = cls(*args, **kwargs)
        try:
            await obj._init()
        except BaseException:
            # Don't leak the UDP socket when the initial sync fails or times out.
            await obj.shutdown()
            raise
        return obj

    async def shutdown(self) -> None:
        if self._client_context:
            await self._client_context.shutdown()

    async def _response(self, request, path, timeout=None):
        timeout = self.REQUEST_TIMEOUT if timeout is None else timeout
        # asyncio.timeout, not wait_for: on Python 3.11 wait_for can swallow the
        # cancellation from the enclosing CONTROL_DEADLINE when it coincides
        # with a reply arriving, so retries ran past the deadline.
        try:
            async with asyncio.timeout(timeout):
                return await request.response
        except TimeoutError:
            raise TimeoutError(
                f"No CoAP response from {self.host}:{self.port}{path} "
                f"within {timeout}s"
            ) from None

    async def _sync(self):
        logger.debug("syncing")
        sync_request = os.urandom(4).hex().upper()
        request = Message(
            code=POST,
            mtype=NON,
            uri=f"coap://{self.host}:{self.port}{self.SYNC_PATH}",
            payload=sync_request.encode(),
        )
        response = await self._response(self._client_context.request(request), self.SYNC_PATH)
        client_key = response.payload.decode()
        if not client_key:
            raise ValueError("Sync response contained empty client key")
        logger.debug("synced: %s", client_key)
        self._encryption_context.set_client_key(client_key)

    async def get_status(self):
        logger.debug("retrieving status")
        request = Message(
            code=GET,
            mtype=NON,
            uri=f"coap://{self.host}:{self.port}{self.STATUS_PATH}",
        )
        # Some devices may not answer a status GET without Observe (#71). Only the
        # first reply is used; closing the client ends the observation.
        request.opt.observe = 0
        response = await self._response(
            self._client_context.request(request), self.STATUS_PATH, self.STATUS_TIMEOUT
        )
        payload_encrypted = response.payload.decode()
        payload = self._encryption_context.decrypt(payload_encrypted)
        logger.debug("status: %s", payload)
        state_reported = json.loads(payload)
        return state_reported["state"]["reported"]

    async def observe_status(self):
        def decrypt_status(response):
            payload_encrypted = response.payload.decode()
            payload = self._encryption_context.decrypt(payload_encrypted)
            logger.debug("observation status: %s", payload)
            status = json.loads(payload)
            return status["state"]["reported"]

        logger.debug("observing status")
        request = Message(
            code=GET,
            mtype=NON,
            uri=f"coap://{self.host}:{self.port}{self.STATUS_PATH}",
        )
        request.opt.observe = 0
        requester = self._client_context.request(request)
        # Only the first response is bounded; the observation itself is
        # long-lived and legitimately quiet between device changes.
        response = await self._response(requester, self.STATUS_PATH, self.STATUS_TIMEOUT)
        yield decrypt_status(response)
        async for response in requester.observation:
            yield decrypt_status(response)

    async def set_control_value(self, key, value, retry_count=5, resync=True) -> bool:
        return await self.set_control_values(
            data={key: value}, retry_count=retry_count, resync=resync
        )

    async def set_control_values(self, data: dict, retry_count=5, resync=True) -> bool:
        try:
            async with asyncio.timeout(self.CONTROL_DEADLINE) as deadline:
                return await self._set_control_values(data, retry_count, resync)
        except TimeoutError:
            if deadline.expired():
                raise TimeoutError(
                    f"CoAP control {list(data)} not acknowledged within "
                    f"{self.CONTROL_DEADLINE}s"
                ) from None
            raise

    async def _set_control_values(self, data: dict, retry_count, resync) -> bool:
        state_desired = {
            "state": {
                "desired": {
                    "CommandType": "app",
                    "DeviceId": "",
                    "EnduserId": "",
                    **data,
                }
            }
        }
        payload = json.dumps(state_desired)
        logger.debug("REQUEST: %s", payload)
        payload_encrypted = self._encryption_context.encrypt(payload)
        request = Message(
            code=POST,
            mtype=NON,
            uri=f"coap://{self.host}:{self.port}{self.CONTROL_PATH}",
            payload=payload_encrypted.encode(),
        )
        response = await self._response(
            self._client_context.request(request), self.CONTROL_PATH
        )
        logger.debug("RESPONSE: %s", response.payload)
        result = json.loads(response.payload)
        if result.get("status") == "success":
            return True
        else:
            if resync:
                logger.debug("set_control_value failed. resyncing...")
                await self._sync()
            if retry_count > 0:
                logger.debug("set_control_value failed. retrying...")
                return await self._set_control_values(data, retry_count - 1, resync)
            logger.error("set_control_value failed: %s", data)
            return False
