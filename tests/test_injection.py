"""The injection rules from README.md, on an HID boot mouse. The device
sends 4-byte reports [buttons, X, Y, wheel]; the test checks what reaches
the host. Then the control rules, on a SourceSink device."""

import copy
import errno
import json
import os
import re
import subprocess

import pytest
import usb.core
import usb.util

from vusb import (PROXY, REPO, char_dev, endpoint, find_device, open_copy, pattern, read,
                  read_in, wait_for)

MOUSE_VID, MOUSE_PID = 0x1209, 0x0005  # pid.codes test VID
# Boot mouse: 3 buttons, then X, Y and wheel as signed bytes.
MOUSE_REPORT_DESC = bytes([
    0x05, 0x01, 0x09, 0x02, 0xA1, 0x01, 0x09, 0x01, 0xA1, 0x00,
    0x05, 0x09, 0x19, 0x01, 0x29, 0x03, 0x15, 0x00, 0x25, 0x01,
    0x95, 0x03, 0x75, 0x01, 0x81, 0x02, 0x95, 0x01, 0x75, 0x05, 0x81, 0x01,
    0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x09, 0x38, 0x15, 0x81, 0x25, 0x7F,
    0x75, 0x08, 0x95, 0x03, 0x81, 0x06,
    0xC0, 0xC0])
PROMPT = 1.0  # seconds


def has_lua():
    """Whether the proxy under test was built with Lua (the Makefile adds
    it when pkg-config finds a Lua library)."""
    result = subprocess.run(["ldd", PROXY], capture_output=True, text=True)
    return "liblua" in result.stdout


# README.md examples for a 4-byte mouse on endpoint 81, with reports the
# device sends and what the host must get. -5 is 0xFB, -10 is 0xF6.
SWAP_CLICKS = [
    {"ep_address": 81, "enable": True,
     "content_pattern": ["\\x01\\x00\\x00\\x00"], "replacement": "\\x02\\x00\\x00\\x00"},
    {"ep_address": 81, "enable": True,
     "content_pattern": ["\\x02\\x00\\x00\\x00"], "replacement": "\\x01\\x00\\x00\\x00"}]
INVERT = [
    {"ep_address": 81, "enable": True,
     "operations": [{"type": "negate", "offset": 1}, {"type": "negate", "offset": 2}]}]
FLIP_AND_HALVE = [
    {"ep_address": 81, "enable": True,
     "operations": [{"type": "xor", "offset": 0, "mask": 3},
                    {"type": "scale", "offset": 1, "factor": 0.5},
                    {"type": "scale", "offset": 2, "factor": 0.5}]}]
BAD_ORDER = [
    {"ep_address": 81, "enable": True, "operations": [{"type": "xor", "offset": 0, "mask": 3}]},
    {"ep_address": 81, "enable": True,
     "operations": [{"type": "negate", "offset": 1}, {"type": "negate", "offset": 2}]}]
GOOD_ORDER = [
    {"ep_address": 81, "enable": True,
     "operations": [{"type": "xor", "offset": 0, "mask": 3},
                    {"type": "negate", "offset": 1},
                    {"type": "negate", "offset": 2}]}]
LUA_INVERT = [
    {"ep_address": 81, "enable": True,
     "script_file": os.path.join(REPO, "scripts", "mouse_invert.lua")}]

CASES = {
    # Only exact matches change: a moving click is left alone.
    "pattern_swap_clicks": (SWAP_CLICKS, [([1, 0, 0, 0], [2, 0, 0, 0]),
                                          ([2, 0, 0, 0], [1, 0, 0, 0]),
                                          ([1, 5, 0, 0], [1, 5, 0, 0])]),
    "operations_invert": (INVERT, [([0, 5, 0xFB, 1], [0, 0xFB, 5, 1])]),
    "operations_flip_and_halve": (FLIP_AND_HALVE, [([1, 10, 0xF6, 0], [2, 5, 0xFB, 0])]),
    # The first rule that changes a packet ends the evaluation.
    "rule_order_bad": (BAD_ORDER, [([1, 5, 5, 0], [2, 5, 5, 0])]),
    "rule_order_good": (GOOD_ORDER, [([1, 5, 5, 0], [2, 0xFB, 0xFB, 0])]),
    "lua_invert": (LUA_INVERT, [([0, 5, 0xFB, 1], [0, 0xFB, 5, 1])]),
}


@pytest.fixture
def mouse(pair, make_gadget):
    gadget = make_gadget(MOUSE_VID, MOUSE_PID, "Boot mouse")
    func = gadget.function("hid.usb0", protocol="2", subclass="1", report_length="4",
                           report_desc=MOUSE_REPORT_DESC)
    pair.plug(gadget)
    gadget.hidg = char_dev(func)
    gadget.address = endpoint(f"{pair.target_sysfs}:1.0", "Interrupt", "in")[0]
    return gadget


@pytest.mark.parametrize("case", [
    pytest.param(name, marks=pytest.mark.skipif(
        name.startswith("lua") and not has_lua(),
        reason="usb-proxy was built without Lua")) for name in CASES])
def test_rules(pair, mouse, start_proxy, tmp_path, case):
    rules, reports = copy.deepcopy(CASES[case])
    # README: ep_address is the device's address in hex digits, so 0x81 is
    # written 81 or "81". Only the string can hold the digits a-f. The first
    # rule gets the number.
    digits = f"{mouse.address:x}"
    assert digits.isdigit(), f"endpoint 0x{digits} can't be written as a number"
    for index, rule in enumerate(rules):
        rule["ep_address"] = digits if index else int(digits)
    path = tmp_path / "injection.json"
    path.write_text(json.dumps({"control": {"modify": [], "ignore": [], "stall": []},
                                "int": rules, "bulk": [], "isoc": []}))
    start_proxy(MOUSE_VID, MOUSE_PID, "--injection_file", str(path))
    link = open_copy(pair.copy_bus, MOUSE_VID, MOUSE_PID)
    fd = os.open(mouse.hidg, os.O_WRONLY)
    try:
        for sent, expected in reports:
            os.write(fd, bytes(sent))
            got = list(read_in(link.ep_in, 4, PROMPT))
            assert got == expected, f"device sent {sent}, host got {got}"
    finally:
        os.close(fd)
        usb.util.dispose_resources(link.dev)


CTRL_VID, CTRL_PID = 0x1209, 0x0001  # no host driver binds to it


def control_rule(*fields, **action):
    """A rule for the requests whose setup packet starts with these fields.
    It matches any value in the fields that are not given."""
    names = ("bRequestType", "bRequest", "wValue", "wIndex", "wLength")
    return {"enable": True, **{n: f"{v:x}" for n, v in zip(names, fields)}, **action}


def change_string(index, old, new):
    """Like the README's example."""
    old, utf16 = old.encode("utf-16le"), new.encode("utf-16le")
    return control_rule(0x80, 6, 0x0300 + index, 0x0409,
                        content_pattern=["".join(f"\\x{b:02x}" for b in old)],
                        replacement="".join(f"\\x{b:02x}" for b in utf16),
                        operations=[{"type": "set", "offset": 0, "value": 2 + len(utf16)}])


def rules_file(tmp_path, rules):
    path = tmp_path / "injection.json"
    path.write_text(json.dumps(rules))
    return str(path)


@pytest.fixture
def control_copy(pair, make_gadget, start_proxy, tmp_path):
    """Factory: the copy of a SourceSink target, with control rules. The
    target keeps the data of request 0x5B and returns it for 0x5C. It
    refuses both if wValue is not 0, and it has no altsetting 1."""
    devs = []

    def start(product="Source/sink", **rules):
        gadget = make_gadget(CTRL_VID, CTRL_PID, product)
        gadget.function("SourceSink.0")
        pair.plug(gadget)
        start_proxy(CTRL_VID, CTRL_PID, "--injection_file",
                    rules_file(tmp_path, {"control": rules}))
        devs.append(find_device(pair.copy_bus, CTRL_VID, CTRL_PID))
        return devs[-1]

    yield start
    for dev in devs:
        usb.util.dispose_resources(dev)


def exchange(dev, data):
    """Give the target data to keep, and return what it kept."""
    dev.ctrl_transfer(0x40, 0x5B, 0, 0, data)
    return bytes(dev.ctrl_transfer(0xC0, 0x5C, 0, 0, len(data)))


def test_readme_example(pair, control_copy):
    """The rule from README.md that changes a product name. Its values are
    numbers, and it leaves wLength out."""
    with open(f"{REPO}/README.md") as f:
        example = re.search(r"Example: change the product name.*?```json\n(.*?)```",
                            f.read(), re.S).group(1)
    control_copy(product="Mouse", **json.loads(example)["control"])
    assert read(f"{pair.copy_sysfs}/product") == "My mouse"


@pytest.mark.parametrize("new", ["Sink/source", "Sink", "My Source/sink"])
def test_change_string(pair, control_copy, new):
    """A name of the same length, a shorter one, and a longer one that
    contains the old one. The host gets as much of it as it asks for."""
    dev = control_copy(modify=[change_string(2, "Source/sink", new)])
    assert read(f"{pair.copy_sysfs}/product") == new
    want = bytes([2 + 2 * len(new), 3]) + new.encode("utf-16le")
    # Not a part of the old string, which has 24 bytes, apart from its first
    # 2 bytes: the pattern doesn't match a part.
    for length in (2, 24, max(24, len(want)), 255):
        assert bytes(dev.ctrl_transfer(0x80, 6, 0x0302, 0x0409, length)) == want[:length]


def test_modify_out(control_copy):
    """The device gets the changed data, which is one byte longer here."""
    dev = control_copy(modify=[control_rule(
        0x40, 0x5B, content_pattern=["\\x01\\x02"], replacement="\\x04\\x05\\x06",
        operations=[{"type": "set", "offset": 0, "value": 0x99}])])
    dev.ctrl_transfer(0x40, 0x5B, 0, 0, bytes([0, 1, 2, 3]))
    assert bytes(dev.ctrl_transfer(0xC0, 0x5C, 0, 0, 5)) == bytes([0x99, 4, 5, 6, 3])


@pytest.mark.skipif(not has_lua(), reason="usb-proxy was built without Lua")
def test_lua_control(control_copy, tmp_path):
    """A script changes OUT data. It has run before, for a request without
    data."""
    script = tmp_path / "count.lua"
    script.write_text("calls = 0\n"
                      "function transform(data, len)\n"
                      "    calls = calls + 1\n"
                      "    data[1] = calls\n"
                      "    return data, len\n"
                      "end\n")
    dev = control_copy(modify=[control_rule(0x40, 0x5B, script_file=str(script))])
    dev.ctrl_transfer(0x40, 0x5B, 0, 0)
    assert exchange(dev, bytes([9, 9])) == bytes([2, 9])


def test_ignore(control_copy):
    """The host gets an ack, or a reply without data, and can go on. The
    device gets none of these requests: it would refuse all but the first."""
    dev = control_copy(ignore=[control_rule(0x40, 0x5B, 0, 0, 8),
                               control_rule(0xC0, 0x5C, 1),
                               control_rule(0x01, 0x0B)])  # SET_INTERFACE
    data = pattern(16, 1)
    assert exchange(dev, data) == data
    dev.ctrl_transfer(0x40, 0x5B, 0, 0, bytes(8))
    assert bytes(dev.ctrl_transfer(0xC0, 0x5C, 1, 0, 8)) == b""
    dev.ctrl_transfer(0xC0, 0x5C, 1, 0, 0)  # no data: Raw Gadget wants an ack
    dev.ctrl_transfer(0x01, 0x0B, 1, 0)
    assert bytes(dev.ctrl_transfer(0xC0, 0x5C, 0, 0, 16)) == data


@pytest.mark.parametrize("setup, data", [
    pytest.param((0xC0, 0x5C, 0, 0), 8, id="in"),
    pytest.param((0x40, 0x5B, 0, 0), bytes(8), id="out"),
    pytest.param((0x01, 0x0B, 0, 0), None, id="set_interface"),
])
def test_stall(control_copy, setup, data):
    """Requests that work without the rule. The host can go on after the
    stall."""
    length = data if isinstance(data, int) else len(data or b"")
    dev = control_copy(stall=[control_rule(*setup, length)])
    with pytest.raises(usb.core.USBError) as error:
        dev.ctrl_transfer(*setup, data)
    assert error.value.errno == errno.EPIPE
    assert exchange(dev, pattern(16, 1)) == pattern(16, 1)


def test_rule_summary(start_proxy, tmp_path):
    """What the rules match, as usb-proxy prints it at startup: hex digits
    as a number or as a string, and any value for a field that is left out."""
    proxy = start_proxy(CTRL_VID, CTRL_PID, "--injection_file", rules_file(tmp_path, {
        "control": {"stall": [{"enable": True, "bRequestType": "0xC0", "bRequest": "5c",
                               "wValue": 302, "wLength": "ff"}]},
        "int": [{"enable": True, "ep_address": "8a"}]}), ready=False)
    wait_for(lambda: "control/stall" in proxy.log(), 5, "the summary of the rules")
    assert "EP 0x8a" in proxy.log()
    assert "bRequestType=0xc0 bRequest=0x5c wValue=0x302 wIndex=any wLength=0xff" in proxy.log()


@pytest.mark.parametrize("value", ["0xzz", "", "81h", "10000", "-1", [81]])
def test_bad_value(start_proxy, tmp_path, value):
    """usb-proxy says so and exits, instead of a crash at the first request."""
    proxy = start_proxy(CTRL_VID, CTRL_PID, "--injection_file", rules_file(tmp_path, {
        "control": {"stall": [{"enable": True, "wLength": value}]}}), ready=False)
    assert proxy.wait_exit(5) == 1
    assert "Invalid value in injection file" in proxy.log()
    if isinstance(value, str):
        assert f': "{value}"' in proxy.log()
