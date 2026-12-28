"""Full-speed and low-speed targets: the 64-byte HID device from PR #37,
limited to that speed. usb-proxy serves their copies at full speed. If the
UDC can't do that, which picky_udc.c simulates, it serves them at high
speed with a converted bInterval. Either way, the host polls the copy's
interrupt IN endpoint at least twice as often as the target's is polled."""

import os

import pytest

from vusb import (HID_PID, HID_REPORT_DESC, HID_VID, endpoint, pattern, read, read_in,
                  read_packets)

full_speed = pytest.mark.parametrize("hid_target", ["full-speed"], indirect=True)
# With remapping, the copy's endpoint descriptors come from usb-proxy's table
# of the gadget's endpoints; without, from the target's own bytes.
remap = pytest.mark.parametrize("options", [[], ["--auto_remap_endpoints"]], ids=["as-is", "remap"])
# The target's bInterval, and the copy's: of the IN endpoint at full speed, and
# of the IN and of the OUT endpoint at high speed. Linux polls the target
# every 1, 4, 4 and 8 ms here, because it rounds down to a power of two, and
# the host of the copy is to poll every 1, 2, 2 and 4 ms. At high speed,
# bInterval n means 2**(n-1) microframes of 125 us, so 5 is 2 ms and 6 is 4 ms.
# A value below 7 stays there if it needs no change, like 1, which is 125 us.
# The OUT endpoint gets the longest period that is not longer than the target's.
SLOW_TARGETS = [("full-speed", "64", 1, 1, 1, 1), ("full-speed", "64", 5, 2, 5, 5),
                ("full-speed", "64", 7, 2, 5, 6), ("full-speed", "64", 10, 4, 6, 7),
                ("low-speed", "8", 10, 4, 6, 7)]  # a low-speed packet holds at most 8 bytes


def speeds(pair):
    """Of the target and of its copy, in Mbit/s."""
    return read(f"{pair.target_sysfs}/speed"), read(f"{pair.copy_sysfs}/speed")


def intervals(pair, direction):
    """bInterval of the target's and of the copy's interrupt endpoint."""
    return [endpoint(f"{dev}:1.0", "Interrupt", direction)[1]
            for dev in (pair.target_sysfs, pair.copy_sysfs)]


def plug_slow_hid(pair, make_gadget, speed, report_length, ms):
    """A HID target whose interrupt endpoints have bInterval ms."""
    gadget = make_gadget(HID_VID, HID_PID, f"{speed} HID", max_speed=speed)
    gadget.function("hid.usb0", protocol="0", subclass="0", report_length=report_length,
                    interval=str(ms), report_desc=HID_REPORT_DESC)
    pair.plug(gadget)
    assert read(f"{pair.target_sysfs}/speed") == {"full-speed": "12", "low-speed": "1.5"}[speed]


def check_data(hid):
    out = pattern(64, seed=3)
    hid.ep_out.write(out, timeout=2000)
    assert read_packets(hid.rfd, len(out), 1.0) == [out]
    report = pattern(64, seed=4)
    os.write(hid.wfd, report)
    assert read_in(hid.ep_in, 64, 1.0) == report


@full_speed
def test_data(pair, hid_target, start_proxy, open_hid):
    start_proxy(HID_VID, HID_PID)
    assert speeds(pair) == ("12", "12")
    check_data(open_hid())


@remap
@pytest.mark.parametrize("speed, report_length, ms, full, high, high_out", SLOW_TARGETS)
def test_interrupt_interval(pair, make_gadget, start_proxy, options, speed, report_length, ms,
                            full, high, high_out):
    """At full speed, bInterval counts ms, as on the target. Hardly any UDC
    can do low speed, so the copy of a low-speed target runs at full speed
    too."""
    plug_slow_hid(pair, make_gadget, speed, report_length, ms)
    start_proxy(HID_VID, HID_PID, *options)
    assert read(f"{pair.copy_sysfs}/speed") == "12"
    assert intervals(pair, "in") == [ms, full]
    assert intervals(pair, "out") == [ms, ms]


@remap
@pytest.mark.parametrize("speed, report_length, ms, full, high, high_out", SLOW_TARGETS)
def test_interrupt_interval_at_high_speed(pair, make_gadget, start_proxy, picky_udc, monkeypatch,
                                          options, speed, report_length, ms, full, high, high_out):
    """The UDC runs at high speed, though it was asked for full speed. There,
    an unchanged bInterval 10 would mean 64 ms."""
    monkeypatch.setenv("FULL_SPEED", "ignore")
    plug_slow_hid(pair, make_gadget, speed, report_length, ms)
    start_proxy(HID_VID, HID_PID, *options, preload=picky_udc)
    assert read(f"{pair.copy_sysfs}/speed") == "480"
    assert intervals(pair, "in") == [ms, high]
    assert intervals(pair, "out") == [ms, high_out]


@full_speed
@pytest.mark.parametrize("answer", ["refuse", "ignore"])
def test_high_speed_udc(pair, hid_target, start_proxy, open_hid, picky_udc, monkeypatch, answer):
    """A UDC that can't run at full speed refuses it, like musb, or runs at
    high speed all the same, like ChipIdea. The copy works either way."""
    monkeypatch.setenv("FULL_SPEED", answer)
    proxy = start_proxy(HID_VID, HID_PID, preload=picky_udc)
    assert speeds(pair) == ("12", "480")
    assert ("trying high speed" in proxy.log()) == (answer == "refuse")
    assert intervals(pair, "in") == [10, 6]
    check_data(open_hid())
