import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from martypy import Marty, MartyConnectException, RICCommsBLE
from martypy.LikeHDLC import LikeHDLC


@pytest.fixture
def radio(monkeypatch):
    device = SimpleNamespace(name=None, address="AA:BB:CC:DD:EE:FF")
    devices = {device.address: (device, SimpleNamespace(local_name="My Marty"))}
    scan = AsyncMock(return_value=devices)
    command = SimpleNamespace(max_write_without_response_size=20)
    client = Mock(is_connected=True, connect=AsyncMock(), disconnect=AsyncMock(),
                  start_notify=AsyncMock(), write_gatt_char=AsyncMock())
    client.services.get_characteristic.return_value = command
    factory = Mock(return_value=client)
    monkeypatch.setitem(sys.modules, "bleak", SimpleNamespace(
        BleakClient=factory, BleakScanner=SimpleNamespace(discover=scan)))
    return SimpleNamespace(devices=devices, device=device, factory=factory,
                           scan=scan, client=client, command=command)


@pytest.mark.parametrize("args", [
    ("bluetooth",), ("bluetooth", "My Marty"),
    ("ble",), ("ble", "My Marty"),
    ("BLE://My Marty",), ("ble", "aa:bb:cc:dd:ee:ff"),
])
def test_marty_round_trip(radio, args):
    # Emulate the RIC command and response characteristics with a small MTU.
    commands = []

    def reply(frame):
        commands.append(bytes(frame[3:-1]))
        response = LikeHDLC.encode(bytes([frame[0], 0x42, 0x01]) + b'{"rslt":"ok","SystemVersion":"1.3.21"}\0')
        notify = radio.client.start_notify.call_args.args[1]
        if commands[-1] == b"hwstatus":
            # Unsolicited ROS power status with 81% remaining, followed by the command response.
            topic = Marty.PUBLISH_TOPIC_POWER
            payload = bytes([81]) + bytes(12)
            header = bytes([0xff, 0xfe, 13, 0, 0xf2, topic, 0])
            checksum = (255 - topic - sum(payload)) & 0xff
            response = LikeHDLC.encode(b"\x00\x80" + header + payload + bytes([checksum])) + response
        for offset in range(0, len(response), 20):
            notify(None, response[offset:offset + 20])

    decoder = LikeHDLC(reply, lambda: pytest.fail("Invalid transmitted frame"))

    async def write(characteristic, data, response):
        assert characteristic is radio.command
        assert len(data) <= 20
        assert response is True
        for byte in data:
            decoder.decodeData(byte)

    radio.client.write_gatt_char.side_effect = write
    marty = Marty(*args)
    try:
        assert marty.is_conn_ready()
        assert marty.get_system_info()["SystemVersion"] == "1.3.21"
        assert marty.get_battery_remaining() == 81
        assert marty.send_ric_rest_cmd_sync("test/" + "x" * 50)["rslt"] == "ok"
        assert commands == [b"v", b"hwstatus", b"test/" + b"x" * 50]
        radio.scan.assert_awaited_once_with(timeout=5, return_adv=True, service_uuids=[RICCommsBLE.SERVICE_UUID])
        assert radio.factory.call_args.args == (radio.device,)
        radio.client.services.get_characteristic.assert_called_once_with(RICCommsBLE.COMMAND_UUID)
        assert radio.client.start_notify.call_args.args[0] == RICCommsBLE.RESPONSE_UUID
        radio.factory.call_args.kwargs["disconnected_callback"](radio.client)
        assert not marty.is_conn_ready()
        with pytest.raises(MartyConnectException, match="closed"):
            marty.send_ric_rest_cmd_sync("v")
    finally:
        marty.close()
        marty.close()
    radio.client.disconnect.assert_awaited_once()


def test_device_selection(radio):
    other = SimpleNamespace(name="My Marty", address="00:11:22:33:44:55")
    radio.devices[other.address] = (other, SimpleNamespace(local_name=None))
    transport = RICCommsBLE()
    for locator in ("", "My Marty"):
        with pytest.raises(MartyConnectException, match="Multiple Martys") as err:
            transport.open({"locator": locator})
        assert other.address in str(err.value) and radio.device.address in str(err.value)
    with pytest.raises(MartyConnectException, match="No Marty V2"):
        transport.open({"locator": "Different name"})
    radio.factory.assert_not_called()
    try:
        assert transport.open({"locator": other.address})
        assert radio.factory.call_args.args == (other,)
    finally:
        transport.close()


def test_partial_connection_cleanup_and_retry(radio):
    radio.client.start_notify.side_effect = OSError("notification failed")
    transport = RICCommsBLE()
    with pytest.raises(MartyConnectException, match="notification failed"):
        transport.open({})
    radio.client.disconnect.assert_awaited_once()
    assert not transport.isOpen()

    radio.client.start_notify.side_effect = None
    radio.client.write_gatt_char.side_effect = OSError("link lost")
    try:
        assert transport.open({})
        with pytest.raises(MartyConnectException, match="link lost"):
            transport.send(b"test")
        assert not transport.isOpen()
    finally:
        transport.close()


def test_missing_bluetooth_dependency(monkeypatch):
    monkeypatch.setitem(sys.modules, "bleak", None)
    with pytest.raises(MartyConnectException, match="python -m pip install --upgrade martypy"):
        Marty("ble")
