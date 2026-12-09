"""Marty V2 Bluetooth Low Energy transport."""
import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from .Exceptions import MartyConnectException
from .LikeHDLC import LikeHDLC
from .RICCommsBase import RICCommsBase

logger = logging.getLogger(__name__)


class RICCommsBLE(RICCommsBase):
    METHODS = ("ble", "bluetooth")
    SERVICE_UUID = "aa76677e-9cfd-4626-a510-0d305be57c8d"
    COMMAND_UUID = "aa76677e-9cfd-4626-a510-0d305be57c8e"
    RESPONSE_UUID = "aa76677e-9cfd-4626-a510-0d305be57c8f"

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._connected = False
        self._loop = None
        self._thread = None
        self._client = None
        self._receiver = None

    def isOpen(self):
        return self._connected

    def open(self, openParams):
        with self._lock:
            if self.isOpen():
                return True
            self.close()
            try:
                from bleak import BleakClient, BleakScanner
            except ImportError as exc:
                raise MartyConnectException(
                    "Could not load Bluetooth support. Run python -m pip install --upgrade martypy "
                    "in the Python environment running your program."
                ) from exc

            self.commsParams.conn = openParams
            self.commsParams.fileTransfer = {"fileBlockMax": 500, "fileBatchAck": 10}
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._run_loop, name="Marty BLE", daemon=True)
            self._thread.start()
            try:
                self._run(self._connect(BleakClient, BleakScanner, openParams.get("locator") or ""), 30)
            except MartyConnectException:
                raise
            except Exception as exc:
                raise MartyConnectException(f"Could not open Bluetooth connection ({exc})") from exc
            finally:
                if not self._connected:
                    self.close()
            return self.isOpen()

    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run(self, operation, timeout):
        # All Bleak operations for this connection belong to the same event loop.
        future = asyncio.run_coroutine_threadsafe(asyncio.wait_for(operation, timeout), self._loop)
        try:
            return future.result()
        finally:
            if not future.done():
                future.cancel()

    async def _connect(self, client_type, scanner, locator):
        devices = await scanner.discover(timeout=5, return_adv=True, service_uuids=[self.SERVICE_UUID])
        matches = []
        for device, advertisement in devices.values():
            name = advertisement.local_name or device.name or ""
            if not locator or locator.casefold() in (name.casefold(), device.address.casefold()):
                matches.append((device, name))
        if not matches:
            target = f" matching {locator!r}" if locator else ""
            raise MartyConnectException(f"No Marty V2 found over Bluetooth{target}")
        if len(matches) > 1:
            choices = ", ".join(f"{name or 'Marty'} ({device.address})" for device, name in matches)
            raise MartyConnectException(f"Multiple Martys found. Choose one by Bluetooth address: {choices}")

        client = client_type(matches[0][0], disconnected_callback=self._disconnected)
        self._client = client
        await client.connect()
        self._command = client.services.get_characteristic(self.COMMAND_UUID)
        if self._command is None:
            raise MartyConnectException("Marty Bluetooth command characteristic is missing")

        # Deliver frames in order, off the BLE loop so application callbacks can send commands.
        self._receiver = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Marty BLE receive")
        hdlc = LikeHDLC(lambda frame: self._receiver.submit(self._deliver, client, frame),
                        lambda: logger.debug("Invalid Bluetooth frame CRC"))

        def notified(characteristic, data):
            for byte in data:
                hdlc.decodeData(byte)

        await client.start_notify(self.RESPONSE_UUID, notified)
        if not client.is_connected:
            raise MartyConnectException("Marty disconnected during Bluetooth setup")
        self._connected = True

    def _deliver(self, client, frame):
        if client is self._client and self._connected and self.rxFrameCB:
            try:
                self.rxFrameCB(frame)
            except Exception:
                logger.exception("Bluetooth receive callback failed")

    def _disconnected(self, client):
        if client is self._client:
            self._connected = False

    def send(self, data):
        # Concurrent callers must finish writing one frame before starting the next.
        with self._lock:
            if not self.isOpen():
                raise MartyConnectException("Marty Bluetooth connection is closed")
            try:
                self._run(self._write(LikeHDLC.encode(data)), 10)
            except Exception as exc:
                self.close()
                raise MartyConnectException(f"Bluetooth write failed ({exc})") from exc

    async def _write(self, frame):
        # Fit each chunk in one ATT packet and let the peripheral acknowledge it
        # before queuing the next one, even when streaming multi-packet frames.
        size = min(512, self._command.max_write_without_response_size)
        for offset in range(0, len(frame), size):
            await self._client.write_gatt_char(self._command, frame[offset:offset + size], response=True)

    def close(self):
        with self._lock:
            if self._loop is None:
                return
            self._connected = False
            try:
                if self._client is not None:
                    self._run(self._client.disconnect(), 10)
            except Exception as exc:
                logger.debug("Bluetooth disconnect failed (%s)", exc)
            finally:
                self._loop.call_soon_threadsafe(self._loop.stop)
                self._thread.join()
                self._loop.close()
                self._loop = None
                self._thread = None
                self._client = None
                if self._receiver is not None:
                    self._receiver.shutdown(wait=False)
                    self._receiver = None
