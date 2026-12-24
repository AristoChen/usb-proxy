"""Control transfers. The proxy has to answer every request, or drop it with
a stall: while one is pending, Raw Gadget refuses all later ones, and ep0
stays dead until the proxy is restarted."""

import ctypes
import errno
import os
import select
import struct
import time

import pytest
import usb.util

from vusb import find_device, pattern, wait_for

VID, PID = 0x1209, 0x0001  # pid.codes test VID; no host driver binds to it
LIMIT = 4096  # bytes; where both usb-proxy's ep0 buffer and libusb end


class Urb(ctypes.Structure):
    """struct usbdevfs_urb in include/uapi/linux/usbdevice_fs.h"""
    _fields_ = [("type", ctypes.c_ubyte), ("endpoint", ctypes.c_ubyte),
                ("status", ctypes.c_int), ("flags", ctypes.c_uint),
                ("buffer", ctypes.c_void_p), ("buffer_length", ctypes.c_int),
                ("actual_length", ctypes.c_int), ("start_frame", ctypes.c_int),
                ("number_of_packets", ctypes.c_int), ("error_count", ctypes.c_int),
                ("signr", ctypes.c_uint), ("usercontext", ctypes.c_void_p)]


USBDEVFS_SUBMITURB = 2 << 30 | ctypes.sizeof(Urb) << 16 | ord("U") << 8 | 10
USBDEVFS_DISCARDURB = ord("U") << 8 | 11
USBDEVFS_REAPURBNDELAY = 1 << 30 | ctypes.sizeof(ctypes.c_void_p) << 16 | ord("U") << 8 | 13
USBDEVFS_RESET = ord("U") << 8 | 20
USBDEVFS_URB_TYPE_CONTROL = 2
libc = ctypes.CDLL(None, use_errno=True)


def usbfs(fd, request, arg):
    # fcntl.ioctl() passes a copy of arg, but the kernel keeps the URB's address.
    if libc.ioctl(fd, ctypes.c_ulong(request), ctypes.byref(arg)) < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))


def control(dev, setup, length=0, then=None, delay=0):
    """Send a control request as a URB, because libusb refuses more than 4096
    bytes. Returns 0 or the errno it failed with. After `delay` s, also send
    the usbfs request `then`, to discard the URB or to reset the device."""
    packet = ctypes.create_string_buffer(struct.pack("<BBHHH", *setup, length), 8 + length)
    urb = Urb(type=USBDEVFS_URB_TYPE_CONTROL, buffer=ctypes.addressof(packet),
              buffer_length=len(packet))
    fd = os.open(f"/dev/bus/usb/{dev.bus:03d}/{dev.address:03d}", os.O_RDWR)
    try:
        usbfs(fd, USBDEVFS_SUBMITURB, urb)
        if then:
            time.sleep(delay)
            try:
                usbfs(fd, then, urb)
            except OSError as e:
                if e.errno != errno.EINVAL:  # the URB to discard is already done
                    raise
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
        assert control(copy, setup, length) == errno.EPIPE
        check_longest(copy, seed=length % 251)


@pytest.mark.parametrize("setup", [
    pytest.param((0x00, 0x09, 0, 0), id="configuration-0"),
    pytest.param((0x00, 0x09, 99, 0), id="configuration-99"),
    # Recipient "device", because usbfs knows that there is no interface 99.
    pytest.param((0x00, 0x0B, 0, 99), id="interface-99"),
    pytest.param((0x01, 0x0B, 99, 0), id="altsetting-99"),
])
def test_unknown_setting(copy, setup):
    """The proxy can't switch to a setting that is not in the descriptors."""
    assert control(copy, setup) == errno.EPIPE
    check_longest(copy, seed=1)


def test_in_without_data(copy):
    """Without a data stage the direction bit means nothing. Raw Gadget takes
    such a request for an OUT one."""
    assert control(copy, (0xC0, 0x5C, 0, 0)) == 0
    check_longest(copy, seed=1)


ANY_REQUEST = pytest.mark.parametrize("setup, length", [
    pytest.param((0xC0, 0x5C, 0, 0), 64, id="in"),
    pytest.param((0x40, 0x5B, 0, 0), 64, id="out"),
    pytest.param((0x40, 0x5B, 0, 0), 0, id="no-data"),
])


@ANY_REQUEST
def test_host_gives_up(copy, setup, length):
    """A host that takes a request back, as after a timeout, gets the right
    answers to its next ones. The delays cover the time that the proxy takes
    to answer."""
    config = copy.ctrl_transfer(0x80, 0x06, 0x0200, 0, 64)
    results = []
    for i in range(100):
        results.append(control(copy, setup, length, USBDEVFS_DISCARDURB, delay=i * 2e-5))
        # Raw Gadget refuses these until the proxy is done with the first one.
        wait_for(lambda: control(copy, (0x80, 0x06, 0x0100, 0), 18) == 0,
                 2, "ep0 to work again", step=0)
        assert copy.ctrl_transfer(0x80, 0x06, 0x0200, 0, 64) == config
    assert errno.ENOENT in results, "every request was answered before the host took it back"
    check_longest(copy, seed=1)


@ANY_REQUEST
def test_reset_during_request(copy, setup, length):
    """The host resets the device while the proxy handles a request."""
    for i in range(8):
        control(copy, setup, length, USBDEVFS_RESET, delay=i * 2e-4)
        check_longest(copy, seed=i)
