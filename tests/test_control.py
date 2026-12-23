"""Control transfers with a long data stage. The host sets wLength, up to
65535, but usb-proxy's ep0 buffer and libusb both end at 4096 bytes."""

import ctypes
import errno
import os
import select
import struct

import pytest
import usb.util

from vusb import find_device, pattern

VID, PID = 0x1209, 0x0001  # pid.codes test VID; no host driver binds to it
LIMIT = 4096


class Urb(ctypes.Structure):
    """struct usbdevfs_urb in include/uapi/linux/usbdevice_fs.h"""
    _fields_ = [("type", ctypes.c_ubyte), ("endpoint", ctypes.c_ubyte),
                ("status", ctypes.c_int), ("flags", ctypes.c_uint),
                ("buffer", ctypes.c_void_p), ("buffer_length", ctypes.c_int),
                ("actual_length", ctypes.c_int), ("start_frame", ctypes.c_int),
                ("number_of_packets", ctypes.c_int), ("error_count", ctypes.c_int),
                ("signr", ctypes.c_uint), ("usercontext", ctypes.c_void_p)]


USBDEVFS_SUBMITURB = 2 << 30 | ctypes.sizeof(Urb) << 16 | ord("U") << 8 | 10
USBDEVFS_REAPURBNDELAY = 1 << 30 | ctypes.sizeof(ctypes.c_void_p) << 16 | ord("U") << 8 | 13
USBDEVFS_URB_TYPE_CONTROL = 2
libc = ctypes.CDLL(None, use_errno=True)


def usbfs(fd, request, arg):
    # fcntl.ioctl() passes a copy of arg, but the kernel keeps the URB's address.
    if libc.ioctl(fd, ctypes.c_ulong(request), ctypes.byref(arg)) < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))


def control_out(dev, setup, data):
    """Send a control OUT request as a URB, because libusb refuses more than
    4096 bytes. Returns 0 or the errno it failed with."""
    packet = ctypes.create_string_buffer(
        struct.pack("<BBHHH", *setup, len(data)) + data, 8 + len(data))
    urb = Urb(type=USBDEVFS_URB_TYPE_CONTROL, buffer=ctypes.addressof(packet),
              buffer_length=len(packet))
    fd = os.open(f"/dev/bus/usb/{dev.bus:03d}/{dev.address:03d}", os.O_RDWR)
    try:
        usbfs(fd, USBDEVFS_SUBMITURB, urb)
        assert select.select([], [fd], [], 5)[1], "the request got no answer for 5 s"
        usbfs(fd, USBDEVFS_REAPURBNDELAY, ctypes.c_void_p())
    finally:
        os.close(fd)
    return -urb.status


@pytest.fixture
def copy(pair, make_gadget, start_proxy):
    gadget = make_gadget(VID, PID, "Source/sink")
    gadget.function("SourceSink.0")
    pair.plug(gadget)
    start_proxy(VID, PID)
    dev = find_device(pair.copy_bus, VID, PID)
    yield dev
    usb.util.dispose_resources(dev)


def check_longest(copy, seed):
    """The target keeps the data of request 0x5B and returns it for 0x5C."""
    data = pattern(LIMIT, seed)
    copy.ctrl_transfer(0x40, 0x5B, 0, 0, data)
    assert bytes(copy.ctrl_transfer(0xC0, 0x5C, 0, 0, LIMIT)) == data


def test_longest(copy):
    check_longest(copy, seed=1)


@pytest.mark.parametrize("setup", [
    pytest.param((0x40, 0x5B, 0, 0), id="vendor"),
    # These two have no data stage, but nothing stops a host from sending one.
    pytest.param((0x00, 0x09, 1, 0), id="set_configuration"),
    pytest.param((0x01, 0x0B, 0, 0), id="set_interface"),
])
def test_too_long(copy, setup):
    for length in (LIMIT + 1, 65535):
        assert control_out(copy, setup, bytes(length)) == errno.EPIPE
        check_longest(copy, seed=length % 251)
