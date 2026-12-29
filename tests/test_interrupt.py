"""Interrupt transfers through the proxy, against the f_hid target from
PR #37: 64-byte reports in both directions."""

import os
import time

import pytest
import usb.core
import usb.util

from vusb import (HID_PID, HID_REPORT_DESC, HID_VID, char_dev, open_copy, pattern, read_in,
                  read_packets, write)

PROMPT = 1.0  # seconds; data normally gets through in a few milliseconds
MAXP = 64


@pytest.fixture
def hid(start_proxy, open_hid):
    start_proxy(HID_VID, HID_PID)
    return open_hid()


def lengths(packets):
    return [len(p) for p in packets]


@pytest.mark.parametrize("size", [32, 100, 64, 16, 128, 8])
def test_interrupt_out(hid, size):
    """Each send reaches the device promptly, as the same packets: full
    64-byte ones, then the short rest. Before PR #37, a send that ended on
    a full packet (64, 128) waited in the proxy until a short one followed."""
    payload = pattern(size, seed=size)
    assert hid.ep_out.write(payload, timeout=2000) == size
    got = read_packets(hid.rfd, size, PROMPT)
    expected = [payload[i:i + MAXP] for i in range(0, size, MAXP)]

    detail = ""
    if sum(lengths(got)) < size:
        # Show whether a short packet pushes the missing data through.
        hid.ep_out.write(b"\xee" * 8, timeout=2000)
        later = read_packets(hid.rfd, size + 8, PROMPT)
        detail = f"; after an 8-byte send it got {lengths(later)}"
    assert got == expected, (
        f"sent {size} bytes, device got packets of {lengths(got)} within "
        f"{PROMPT} s, expected {lengths(expected)}{detail}")


def test_interrupt_in_idle(hid):
    """An idle IN endpoint yields nothing for 4 s. Before PR #37 the proxy
    forwarded every libusb read timeout as a zero-length packet."""
    zlps, data = 0, 0
    end = time.monotonic() + 4
    while (left := end - time.monotonic()) > 0:
        try:
            packet = hid.ep_in.read(MAXP, timeout=max(1, int(left * 1000)))
        except usb.core.USBTimeoutError:
            break
        if len(packet):
            data += 1
        else:
            zlps += 1
    assert (zlps, data) == (0, 0), (
        f"idle endpoint gave {zlps} zero-length and {data} data packets in 4 s")


def test_interrupt_in_report(hid):
    """A 64-byte report from the device reaches the host intact."""
    report = pattern(MAXP, seed=9)
    os.write(hid.wfd, report)
    assert read_in(hid.ep_in, MAXP, PROMPT) == report


@pytest.mark.parametrize("hid_target, queued", [(None, 8), ("full-speed", 1),
                                                (("full-speed", "2"), 4),
                                                (("full-speed", "32"), 1)], indirect=["hid_target"],
                         ids=["high-speed", "full-speed", "full-speed-2ms", "full-speed-32ms"])
def test_interrupt_in_backlog(start_proxy, open_hid, queued):
    """While the host does not poll, the proxy reads only a few reports from
    the device. If the device has one for every poll, each report that waits
    in the proxy makes all later ones late. The proxy queues what the host
    polls for in 4 ms, and at least one report. The host polls the copy
    twice as often as the target is polled: every 0.5 ms for the high-speed
    target (bInterval 4, 1 ms), which makes eight reports, every 4 ms for
    the full-speed one (bInterval 10, polled every 8 ms), which makes one,
    every ms for a full-speed one with bInterval 2, which makes four, and
    every 16 ms for one with bInterval 32, which still makes one. The queue
    used to take 32."""
    proxy = start_proxy(HID_VID, HID_PID, "-v")
    hid = open_hid()
    os.set_blocking(hid.wfd, False)
    sent = []
    quiet = time.monotonic() + PROMPT
    while time.monotonic() < quiet:
        report = pattern(32, seed=len(sent))  # f_hid adds a ZLP to a full packet
        try:
            os.write(hid.wfd, report)
        except BlockingIOError:  # the target still holds the last one
            time.sleep(0.01)
            continue
        sent.append(report)
        quiet = time.monotonic() + PROMPT
    # Two more are on their way to the host: dummy_hcd takes one packet into
    # its FIFO at once, and the proxy tries to send the next one.
    assert proxy.log().count("enqueued 32 bytes") == queued + 2
    assert [read_in(hid.ep_in, MAXP, PROMPT) for _ in sent] == sent


def test_second_configuration(pair, make_gadget, start_proxy):
    """The HID function is in configuration 2. When the host switches to it,
    so does the proxy on the target, and there usbhid binds to it first."""
    gadget = make_gadget(HID_VID, HID_PID, "HID in configuration 2")
    gadget.function("Loopback.0")
    func = gadget.function("hid.usb0", 2, protocol="0", subclass="0", report_length="64",
                           report_desc=HID_REPORT_DESC)
    pair.plug(gadget)
    start_proxy(HID_VID, HID_PID)
    for config in "1", "2":
        write(f"{pair.copy_sysfs}/bConfigurationValue", config)
    hid = open_copy(pair.copy_bus, HID_VID, HID_PID)
    report = pattern(MAXP, seed=3)
    write(char_dev(func), report)
    assert read_in(hid.ep_in, MAXP, PROMPT) == report
    usb.util.dispose_resources(hid.dev)
