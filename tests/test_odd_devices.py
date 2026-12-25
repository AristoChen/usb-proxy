"""Targets that the test kernel's configfs can't make. raw_device.py serves
their descriptors."""

import struct
import subprocess
import sys

import pytest

from vusb import HID_REPORT_DESC, REPO, configured, wait_for

VID, PID = 0x1209, 0x0001  # pid.codes test VID


def hid_interface(number, ep_address):
    """An interface that usbhid binds to, with an interrupt IN endpoint."""
    return [bytes([9, 4, number, 0, 1, 3, 0, 0, 0]),
            bytes([9, 0x21, 0x11, 0x01, 0, 1, 0x22, len(HID_REPORT_DESC), 0]),
            bytes([7, 5, ep_address, 3, 64, 0, 4])]


@pytest.fixture
def plug(pair, make_gadget):
    """Function that plugs in a target with one configuration, made of the
    given descriptors, and waits until the host has configured it.
    make_gadget is there because its teardown waits for empty buses."""
    devices = []

    def start(*descriptors):
        body = b"".join(descriptors)
        interfaces = {d[2] for d in descriptors if d[1] == 4}
        device = struct.pack("<BBHBBBBHHHBBBB", 18, 1, 0x0200, 0, 0, 0, 64, VID, PID, 0, 0, 0, 0, 1)
        config = struct.pack("<BBHBBBBB", 9, 2, 9 + len(body), len(interfaces), 1, 0, 0x80, 50)
        devices.append(subprocess.Popen(
            [sys.executable, f"{REPO}/tests/raw_device.py", pair.target_udc,
             device.hex(), (config + body).hex(), HID_REPORT_DESC.hex()]))
        wait_for(lambda: configured(pair.target_sysfs), 10, "the target to be configured")

    yield start
    for device in devices:
        device.kill()
        device.wait()


def test_no_strings(plug, start_proxy):
    """A device doesn't need to have string descriptors."""
    plug(*hid_interface(0, 0x81))
    start_proxy(VID, PID)
