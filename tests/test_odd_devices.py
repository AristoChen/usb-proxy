"""Targets that the test kernel's configfs can't make. raw_device.py serves
their descriptors."""

import errno
import os
import struct
import subprocess
import sys

import pytest
import usb.core
import usb.util

from vusb import HID_REPORT_DESC, REPO, claim, configured, find_device, read, read_in, wait_for

VID, PID = 0x1209, 0x0001  # pid.codes test VID
ISOCHRONOUS, BULK, INTERRUPT = 1, 2, 3
VIDEO = 14
FULL_SPEED = "02"  # enum usb_device_speed

with_and_without_remapping = pytest.mark.parametrize(
    "options", [[], ["--auto_remap_endpoints"]], ids=["as-is", "remap"])


def hid_interface(number, ep_address):
    """An interface that usbhid binds to, with an interrupt IN endpoint."""
    return [bytes([9, 4, number, 0, 1, 3, 0, 0, 0]),
            bytes([9, 0x21, 0x11, 0x01, 0, 1, 0x22, len(HID_REPORT_DESC), 0]),
            bytes([7, 5, ep_address, 3, 64, 0, 4])]


def altsetting(number, *endpoints, interface_class=255):
    """An altsetting of interface 0, with endpoints (address, type, size)."""
    return [bytes([9, 4, 0, number, len(endpoints), interface_class, 0, 0, 0]),
            *(struct.pack("<BBBBHB", 7, 5, *endpoint, 4) for endpoint in endpoints)]


@pytest.fixture
def plug(pair, make_gadget):
    """Function that plugs in a target with one configuration, made of the
    given descriptors, and waits until the host has configured it.
    make_gadget is there because its teardown waits for empty buses."""
    devices = []

    def start(*descriptors, speed=()):
        body = b"".join(descriptors)
        interfaces = {d[2] for d in descriptors if d[1] == 4}
        device = struct.pack("<BBHBBBBHHHBBBB", 18, 1, 0x0200, 0, 0, 0, 64, VID, PID, 0, 0, 0, 0, 1)
        config = struct.pack("<BBHBBBBB", 9, 2, 9 + len(body), len(interfaces), 1, 0, 0x80, 50)
        devices.append(subprocess.Popen(
            [sys.executable, f"{REPO}/tests/raw_device.py", pair.target_udc,
             device.hex(), (config + body).hex(), HID_REPORT_DESC.hex(), *speed]))
        wait_for(lambda: configured(pair.target_sysfs), 10, "the target to be configured")

    yield start
    for device in devices:
        device.kill()
        device.wait()


def test_no_strings(plug, start_proxy):
    """A device doesn't need to have string descriptors."""
    plug(*hid_interface(0, 0x81))
    start_proxy(VID, PID)


def test_interface_numbers(pair, plug, start_proxy):
    """The interfaces are numbered 0 and 2. The proxy takes both from usbhid.
    While a driver has one, the kernel refuses to set the configuration, and
    requests to that interface fail."""
    plug(*hid_interface(0, 0x81), *hid_interface(2, 0x82))
    for number in 0, 2:
        wait_for(lambda: os.path.exists(f"{pair.target_sysfs}:1.{number}/driver"),
                 5, "usbhid to bind to the target")
    proxy = start_proxy(VID, PID)
    dev = find_device(pair.copy_bus, VID, PID)
    for number in 0, 2:
        claim(dev, number)
        report = dev.ctrl_transfer(0x81, 6, 0x2200, number, 255)
        assert bytes(report) == HID_REPORT_DESC, f"interface {number}"
    assert "Error setting configuration" not in proxy.log()
    usb.util.dispose_resources(dev)


@with_and_without_remapping
def test_empty_endpoint(pair, plug, start_proxy, options):
    """The isochronous endpoints of a Bluetooth adapter have size 0 in
    altsetting 0. Raw Gadget refuses to enable them, but the host can use
    both altsettings."""
    plug(*altsetting(0, (0x82, ISOCHRONOUS, 0)), *altsetting(1, (0x81, INTERRUPT, 64)))
    start_proxy(VID, PID, *options)
    dev = find_device(pair.copy_bus, VID, PID)
    claim(dev, 0)
    for number in 1, 0:
        dev.ctrl_transfer(0x01, 11, number, 0, timeout=5000)  # SET_INTERFACE
        assert read(f"{pair.target_sysfs}:1.0/bAlternateSetting") == str(number)
    usb.util.dispose_resources(dev)


@with_and_without_remapping
def test_refused_endpoint(pair, plug, start_proxy, options):
    """dummy_hcd has no isochronous endpoints. The other ones of altsetting 0
    work, also when the host comes back to it. The host gets a stall when it
    asks for altsetting 2, at once, although that has an idle endpoint, and
    the altsetting that it has still works."""
    plug(*altsetting(0, (0x02, ISOCHRONOUS, 64), (0x81, INTERRUPT, 64), (0x82, ISOCHRONOUS, 64)),
         *altsetting(1, (0x83, INTERRUPT, 64)),
         *altsetting(2, (0x84, BULK, 512), (0x85, ISOCHRONOUS, 64)))
    start_proxy(VID, PID, *options)
    dev = find_device(pair.copy_bus, VID, PID)
    claim(dev, 0)
    for number, address in [(0, 0x81), (1, 0x83)] * 2:
        dev.set_interface_altsetting(0, number)
        endpoint = usb.util.find_descriptor(dev[0][(0, number)], bmAttributes=INTERRUPT)
        assert read_in(endpoint, 64, 2) == bytes([address] * 64)
        with pytest.raises(usb.core.USBError) as error:
            dev.ctrl_transfer(0x01, 11, 2, 0, timeout=500)  # SET_INTERFACE
        assert error.value.errno == errno.EPIPE
        assert read(f"{pair.target_sysfs}:1.0/bAlternateSetting") == str(number)
        assert read_in(endpoint, 64, 2) == bytes([address] * 64)
    usb.util.dispose_resources(dev)


@with_and_without_remapping
@pytest.mark.parametrize("udc_speed, isochronous", [("12", 4), ("480", 7)],
                         ids=["full-speed", "high-speed"])
def test_full_speed_intervals(pair, plug, start_proxy, picky_udc, monkeypatch, options,
                              udc_speed, isochronous):
    """A full-speed target whose endpoints all have bInterval 4. For an
    isochronous one, that is a packet every 2**3 ms. If the UDC can only run
    at high speed, which picky_udc.c simulates, the copy says 7 for the same
    period, 2**6 microframes. A bulk endpoint's value means nothing, and
    stays."""
    if udc_speed == "480":
        monkeypatch.setenv("FULL_SPEED", "ignore")
    plug(*altsetting(0, (0x81, INTERRUPT, 64)),
         *altsetting(1, (0x82, ISOCHRONOUS, 64), (0x02, ISOCHRONOUS, 64), (0x83, BULK, 64)),
         speed=[FULL_SPEED])
    assert read(f"{pair.target_sysfs}/speed") == "12"
    start_proxy(VID, PID, *options, preload=picky_udc)
    assert read(f"{pair.copy_sysfs}/speed") == udc_speed
    with open(f"{pair.copy_sysfs}/descriptors", "rb") as f:
        blob = f.read()
    intervals = []
    while blob:
        if blob[1] == 5 and blob[3] != INTERRUPT:
            intervals.append((blob[3], blob[6]))
        blob = blob[blob[0]:]
    assert intervals == [(ISOCHRONOUS, isochronous), (ISOCHRONOUS, isochronous), (BULK, 4)]


def test_remapped_altsettings(pair, plug, start_proxy):
    """With --auto_remap_endpoints, the host gets the altsetting that it asks
    for if the UDC can host it. UAS disks have two with endpoints, too."""
    plug(*altsetting(0, (0x81, INTERRUPT, 64)), *altsetting(1, (0x81, INTERRUPT, 64)))
    start_proxy(VID, PID, "--auto_remap_endpoints")
    dev = find_device(pair.copy_bus, VID, PID)
    claim(dev, 0)
    for number in 1, 0:
        dev.set_interface_altsetting(0, number)
        assert read(f"{pair.target_sysfs}:1.0/bAlternateSetting") == str(number)
    usb.util.dispose_resources(dev)


def test_remapped_camera(pair, plug, start_proxy):
    """With --auto_remap_endpoints, isochronous endpoints of the copy have one
    packet per microframe. If a camera's host asks for an altsetting with more,
    it gets another one. This camera has interrupt endpoints, because dummy_hcd
    has no isochronous ones."""
    plug(*altsetting(0, interface_class=VIDEO),
         *altsetting(1, (0x81, INTERRUPT, 1 << 11 | 768), interface_class=VIDEO),
         *altsetting(2, (0x81, INTERRUPT, 1024), interface_class=VIDEO))
    start_proxy(VID, PID, "--auto_remap_endpoints")
    dev = find_device(pair.copy_bus, VID, PID)
    claim(dev, 0)
    dev.set_interface_altsetting(0, 1)
    assert read(f"{pair.target_sysfs}:1.0/bAlternateSetting") == "2"
    usb.util.dispose_resources(dev)


def test_remapped_addresses(pair, plug, start_proxy):
    """With --auto_remap_endpoints, each of 30 endpoints gets its own address.
    The isochronous ones fit nowhere, and take no place from the interrupt
    ones, which need all interrupt IN endpoints that dummy_hcd has."""
    interrupt = [0x80 | number for number in (3, 4, 5, 7, 8, 9, 10, 15)]
    isochronous = {*range(0x01, 0x10), *range(0x81, 0x90)} - {*interrupt}
    plug(*altsetting(0, *[(address, ISOCHRONOUS, 64) for address in sorted(isochronous)],
                     *[(address, INTERRUPT, 64) for address in interrupt]))
    start_proxy(VID, PID, "--auto_remap_endpoints")
    dev = find_device(pair.copy_bus, VID, PID)
    claim(dev, 0)
    endpoints = dev[0][(0, 0)].endpoints()
    assert len({endpoint.bEndpointAddress for endpoint in endpoints}) == 30
    assert {read_in(endpoint, 64, 2)[:1] for endpoint in endpoints
            if endpoint.bmAttributes == INTERRUPT} == {bytes([address]) for address in interrupt}
    usb.util.dispose_resources(dev)
