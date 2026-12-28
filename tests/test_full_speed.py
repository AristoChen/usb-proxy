"""A full-speed target: the 64-byte HID device from PR #37, limited to
full speed. usb-proxy always serves its copy at high speed. One test also
has a low-speed target."""

import os

import pytest

from vusb import (HID_PID, HID_REPORT_DESC, HID_VID, endpoint, pattern, read, read_in,
                  read_packets)

full_speed = pytest.mark.parametrize("hid_target", ["full-speed"], indirect=True)


def high_speed_interval(ms):
    """The copy's bInterval for a full-speed or low-speed interrupt endpoint
    polled every ms. Below 7, the same number means a shorter period at high
    speed, and stays. From 7 on, it is the longest period 2**(bInterval-1)
    microframes that is not longer."""
    return ms if ms < 7 else (8 * ms).bit_length()


assert [high_speed_interval(ms) for ms in (1, 6, 7, 10, 16, 255)] == [1, 6, 6, 7, 8, 11]


@full_speed
def test_speeds(pair, hid_target, start_proxy):
    start_proxy(HID_VID, HID_PID)
    assert read(f"{pair.target_sysfs}/speed") == "12"
    assert read(f"{pair.copy_sysfs}/speed") == "480"


@full_speed
def test_data(hid_target, start_proxy, open_hid):
    start_proxy(HID_VID, HID_PID)
    hid = open_hid()
    out = pattern(64, seed=3)
    hid.ep_out.write(out, timeout=2000)
    assert read_packets(hid.rfd, len(out), 1.0) == [out]
    report = pattern(64, seed=4)
    os.write(hid.wfd, report)
    assert read_in(hid.ep_in, 64, 1.0) == report


# With remapping, the copy's endpoint descriptors come from usb-proxy's table
# of the gadget's endpoints; without, from the target's own bytes.
@pytest.mark.parametrize("options", [[], ["--auto_remap_endpoints"]], ids=["as-is", "remap"])
@pytest.mark.parametrize("speed, report_length, ms", [
    ("full-speed", "64", 5), ("full-speed", "64", 7), ("full-speed", "64", 10),
    ("low-speed", "8", 10)])        # a low-speed packet holds at most 8 bytes
def test_interrupt_interval(pair, make_gadget, start_proxy, options, speed, report_length, ms):
    """The target counts bInterval in ms. Unchanged, 10 would mean 64 ms on
    the copy."""
    gadget = make_gadget(HID_VID, HID_PID, f"{speed} HID", max_speed=speed)
    gadget.function("hid.usb0", protocol="0", subclass="0", report_length=report_length,
                    interval=str(ms), report_desc=HID_REPORT_DESC)
    pair.plug(gadget)
    assert read(f"{pair.target_sysfs}/speed") == {"full-speed": "12", "low-speed": "1.5"}[speed]
    start_proxy(HID_VID, HID_PID, *options)
    for direction in "in", "out":
        assert endpoint(f"{pair.target_sysfs}:1.0", "Interrupt", direction)[1] == ms
        copy_interval = endpoint(f"{pair.copy_sysfs}:1.0", "Interrupt", direction)[1]
        assert copy_interval == high_speed_interval(ms), (
            f"the target polls every {ms} ms; the copy's bInterval is "
            f"{copy_interval}, {2 ** (copy_interval - 1) / 8:g} ms at high speed")
