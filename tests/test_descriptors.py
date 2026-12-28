"""The copy presents the target's descriptors and strings, changed only
where usb-proxy changes them on purpose (see expected_copy())."""

import glob
import os

import pytest

from vusb import HID_PID, HID_REPORT_DESC, HID_VID, endpoint, find_device, read, wait_for, write

COMPOSITE_VID, COMPOSITE_PID = 0x1209, 0x0006  # pid.codes test VID
STRING_VID, STRING_PID = 0x1209, 0x0007

NAMES = {1: "device", 2: "configuration", 4: "interface", 5: "endpoint",
         11: "interface association", 0x21: "HID", 0x24: "class-specific interface"}


def expected_copy(descriptors, speed):
    """The target's descriptors with usb-proxy's deliberate changes applied.

    - bMaxPacketSize0 is raised to 64 (bmaxpacketsize0_must_greater_than_64,
      on by default). dummy_udc's ep0 is always 64, so it shows no change.
    - The host polls an interrupt IN endpoint of the copy twice as often as
      the target's is polled, if the speed allows. At high speed ("480"),
      where bInterval n means 2**(n-1) microframes, that is one less. At
      full speed, where it means ms, and Linux polls at the next lower
      power of two, it is half of that. Linux reads a value above 16 of
      a high-speed device as ms too, because some devices say it so: 17 is
      polled every 16 ms. Its copy says 7, which is 8 ms, and not 16,
      which is valid and means 4 s.
    - If the UDC can't run at full speed, the copy of a full-speed or
      low-speed target runs at high speed, and a bInterval of 7 or more of
      its interrupt endpoints is converted. dummy_udc can, so it shows no
      change; test_full_speed.py checks the conversion.
    """
    blob = bytearray(descriptors)
    blob[7] = max(blob[7], 64)
    offset = 0
    while offset + 2 <= len(blob) and blob[offset] >= 2:
        if blob[offset + 1] == 5 and blob[offset + 2] & 0x80 and blob[offset + 3] & 3 == 3:
            interval = blob[offset + 6]
            if speed != "480":
                copy = 2 ** (interval.bit_length() - 1) // 2
            elif interval > 16:
                copy = interval.bit_length() + 2
            else:
                copy = interval - 1
            blob[offset + 6] = max(copy, 1)
        offset += blob[offset]
    return bytes(blob)


def split(blob):
    """The descriptors in a sysfs `descriptors` blob, one per element."""
    out = []
    while len(blob) >= 2 and blob[0] >= 2:
        out.append(blob[:blob[0]])
        blob = blob[blob[0]:]
    return out


def strings(sysfs_dev):
    """The device's strings and each interface's, as the host read them."""
    out = {}
    for path in [f"{sysfs_dev}/{name}" for name in ("manufacturer", "product", "serial")] + \
            [f"{intf}/interface" for intf in sorted(glob.glob(f"{sysfs_dev}:*"))]:
        name = path.removeprefix(sysfs_dev)
        out[name] = read(path) if os.path.exists(path) else None
    return out


def raw(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def check_copy(pair):
    speed = read(f"{pair.target_sysfs}/speed")
    target = split(expected_copy(raw(f"{pair.target_sysfs}/descriptors"), speed))
    copy = split(raw(f"{pair.copy_sysfs}/descriptors"))
    diffs = [f"descriptor #{i} ({NAMES.get(t[1], hex(t[1]))}): target {t.hex(' ')}, "
             f"copy {c.hex(' ')}" for i, (t, c) in enumerate(zip(target, copy)) if t != c]
    if len(target) != len(copy):
        diffs.append(f"the target has {len(target)} descriptors, the copy {len(copy)}")
    assert not diffs, "\n".join(diffs)
    assert strings(pair.copy_sysfs) == strings(pair.target_sysfs)
    # Only a device with bcdUSB >= 0x0201 has a BOS: here only the composite
    # target, with WebUSB on. Otherwise both lack one.
    assert raw(f"{pair.copy_sysfs}/bos_descriptors") == raw(f"{pair.target_sysfs}/bos_descriptors")
    assert read(f"{pair.copy_sysfs}/speed") == speed


@pytest.mark.parametrize("hid_target, copy_in", [(None, 3), ((None, "1"), 1), ((None, "17"), 7),
                                                 ("full-speed", 4)], indirect=["hid_target"],
                         ids=["high-speed", "high-speed-125us", "high-speed-17ms", "full-speed"])
def test_hid_descriptors(pair, hid_target, start_proxy, copy_in):
    """The second target has bInterval 1, which can't get smaller, and the
    third one 17, which is not valid at high speed. copy_in is the bInterval
    of the copy's interrupt IN endpoint."""
    start_proxy(HID_VID, HID_PID)
    check_copy(pair)
    assert endpoint(f"{pair.copy_sysfs}:1.0", "Interrupt", "in")[1] == copy_in


def test_composite_descriptors(pair, make_gadget, start_proxy, record_testsuite_property):
    """Several functions in one configuration: an interface association,
    alternate settings and class-specific descriptors. WebUSB, where the
    kernel's configfs has it, gives the target a BOS to compare too, and the
    JUnit property composite_bos_coverage says which way it went."""
    gadget = make_gadget(COMPOSITE_VID, COMPOSITE_PID, "Composite")
    gadget.function("hid.usb0", protocol="0", subclass="0", report_length="64",
                    report_desc=HID_REPORT_DESC)
    gadget.function("ncm.usb0")
    storage = gadget.function("mass_storage.0")
    write(f"{storage}/lun.0/removable", "1")  # so it needs no backing file
    webusb = os.path.isdir(f"{gadget.path}/webusb")
    record_testsuite_property("composite_bos_coverage", "forwarded" if webusb else
                              "absent on both (no configfs WebUSB in this kernel)")
    if webusb:
        write(f"{gadget.path}/webusb/bVendorCode", "0x42")
        write(f"{gadget.path}/webusb/landingPage", "https://example.com/usb-proxy")
        write(f"{gadget.path}/webusb/use", "1")
    pair.plug(gadget)
    start_proxy(COMPOSITE_VID, COMPOSITE_PID)
    if webusb:
        assert raw(f"{pair.target_sysfs}/bos_descriptors"), "WebUSB is on but the target has no BOS"
    check_copy(pair)


def test_string_of_whole_packets(pair, make_gadget, start_proxy):
    """A 64-byte string descriptor, asked for with wLength 255 as hosts do,
    arrives promptly. Asked for with wLength 64, it gets no empty packet after
    it."""
    product = "A product name of 31 characters"  # 2 + 2 * 31 = 64 bytes
    gadget = make_gadget(STRING_VID, STRING_PID, product)
    gadget.function("hid.usb0", protocol="0", subclass="0", report_length="64",
                    report_desc=HID_REPORT_DESC)
    pair.plug(gadget)
    proxy = start_proxy(STRING_VID, STRING_PID)
    dev = find_device(pair.copy_bus, STRING_VID, STRING_PID)
    done = "ep0: transferred 64 bytes (in)"
    answers = proxy.log().count(done)
    for length in (64, 255):
        descriptor = dev.ctrl_transfer(0x80, 6, 0x0300 | dev.iProduct, 0x0409, length, timeout=1000)
        assert bytes(descriptor[2:]).decode("utf-16-le") == product
        # While the UDC still has an empty packet to send, the proxy's
        # transfer goes on.
        answers += 1
        wait_for(lambda: proxy.log().count(done) >= answers, 1, "the proxy's transfer to end")
