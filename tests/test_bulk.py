"""Bulk transfers through the proxy, against an f_loopback target that
sends every OUT transfer back on its IN endpoint."""

import struct
import threading
import time

import pytest
import usb.core
import usb.util

from vusb import open_copy, pattern, read, write

LB_VID, LB_PID = 0x1209, 0x0001  # pid.codes test VID; no host driver binds to it
MAXP = 512


@pytest.fixture
def loopback(request, pair, make_gadget, start_proxy):
    """Parametrize it indirectly with a max_speed for a slower target."""
    gadget = make_gadget(LB_VID, LB_PID, "Loopback", max_speed=getattr(request, "param", None))
    # 512-byte requests: the target completes and echoes each full packet as
    # it arrives. With bigger ones it would wait for a short packet itself.
    gadget.function("Loopback.0", bulk_buflen=str(MAXP))
    pair.plug(gadget)
    start_proxy(LB_VID, LB_PID)
    link = open_copy(pair.copy_bus, LB_VID, LB_PID)
    yield link
    usb.util.dispose_resources(link.dev)


def echo(link, payload, zlp=False, timeout=2):
    """Send payload, followed by a zero-length packet if zlp, and return
    what comes back within timeout s. The echo is read while sending, as
    the target holds only 32 requests."""
    got = bytearray()

    def reader():
        end = time.monotonic() + timeout
        while len(got) < len(payload) and (left := end - time.monotonic()) > 0:
            size = -(-(len(payload) - len(got)) // MAXP) * MAXP  # whole packets
            try:
                got.extend(link.ep_in.read(size, timeout=max(1, int(left * 1000))))
            except usb.core.USBTimeoutError:
                break

    thread = threading.Thread(target=reader)
    thread.start()
    link.ep_out.write(payload, timeout=timeout * 1000)
    if zlp:
        link.ep_out.write(b"", timeout=timeout * 1000)
    thread.join()
    return bytes(got)


@pytest.mark.parametrize("size", [100, 1000, 4096, 8192, 65536])
def test_echo(loopback, size):
    """Transfers that end on a short packet, or fill whole 4096-byte
    requests, come back intact."""
    payload = pattern(size, seed=size % 251)
    got = echo(loopback, payload)
    assert got == payload, f"sent {size} bytes, got back {len(got)}"


@pytest.mark.parametrize("size", [512, 1024, 4608])
def test_echo_full_packet(loopback, size):
    """A transfer that ends on a full packet, with no ZLP after it."""
    payload = pattern(size, seed=size % 251)
    got = echo(loopback, payload)
    assert got == payload, f"sent {size} bytes, got back {len(got)}"


def test_echo_full_packet_zlp(loopback):
    """The same, ended by a zero-length packet, as a host may do."""
    payload = pattern(512, seed=5)
    assert echo(loopback, payload, zlp=True) == payload


@pytest.mark.parametrize("loopback", ["full-speed"], indirect=True)
def test_echo_full_speed(pair, loopback):
    """A full-speed target has bulk packets of 64 bytes, which no high-speed
    device may have, so its copy must run at full speed too."""
    assert read(f"{pair.copy_sysfs}/speed") == "12"
    for size in (100, 512, 4096):
        payload = pattern(size, seed=size % 251)
        assert echo(loopback, payload) == payload, size


def test_slow_device(loopback):
    """A device that takes no data for 8 s: the host is held back, and
    afterwards every packet arrives once and in order."""
    count, per_write = 256, 8
    packets = [struct.pack("<I", i) * (MAXP // 4) for i in range(count)]
    written = []

    def writer():
        for i in range(0, count, per_write):
            loopback.ep_out.write(b"".join(packets[i:i + per_write]), timeout=30000)
            written.append(i)

    # Nobody reads the echo, so the target runs out of requests and NAKs.
    thread = threading.Thread(target=writer)
    thread.start()
    time.sleep(8)
    accepted = len(written) * per_write

    got = []
    while len(got) < count:
        try:
            got.append(bytes(loopback.ep_in.read(MAXP, timeout=3000)))
        except usb.core.USBTimeoutError:
            break
    thread.join()
    numbers = [struct.unpack_from("<I", p)[0] for p in got]
    assert numbers == list(range(count))
    assert got == packets
    assert accepted < count, "the proxy took all the data while the device was stalled"


def test_switch_configuration(pair, make_gadget, start_proxy):
    """The host switches between configurations with one and two interfaces."""
    gadget = make_gadget(LB_VID, LB_PID, "Two configurations")
    for name, config in (("Loopback.0", 1), ("Loopback.1", 2), ("Loopback.2", 2)):
        gadget.function(name, config, bulk_buflen=str(MAXP))
    pair.plug(gadget)
    start_proxy(LB_VID, LB_PID)
    for config in (2, 1, 2):
        write(f"{pair.copy_sysfs}/bConfigurationValue", str(config))
        for interface in range(config):
            link = open_copy(pair.copy_bus, LB_VID, LB_PID, interface)
            payload = pattern(1000, seed=10 * config + interface)
            assert echo(link, payload) == payload, f"configuration {config}, interface {interface}"
            usb.util.dispose_resources(link.dev)
