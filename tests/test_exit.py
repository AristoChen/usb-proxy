"""How the proxy stops: on one signal, and when the target is unplugged, but
not when another device is. Before PR #37 it hung in the first two cases:
main() joined the hotplug thread, which never returns."""

import contextlib
import json
import os
import signal
import subprocess
import sys

import pytest
import usb.core

from vusb import HID_PID, HID_VID, find_device, pattern, read_in, read_packets, wait_for, write

EXIT_TIMEOUT = 5  # seconds


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=lambda s: s.name)
def test_signal_stops_proxy(hid_target, start_proxy, sig):
    """One SIGINT or SIGTERM stops the proxy, with status 0."""
    proxy = start_proxy(HID_VID, HID_PID)
    proxy.send_signal(sig)
    status = proxy.wait_exit(EXIT_TIMEOUT)
    assert status == 0, (
        f"after one {sig.name}: " +
        (f"exit status {status}" if status is not None else
         f"still running after {EXIT_TIMEOUT} s") +
        f"\n--- proxy log tail ---\n{proxy.tail()}")


def test_signal_while_waiting(start_proxy):
    """One signal also stops a proxy that has not found its device yet."""
    proxy = start_proxy(HID_VID, HID_PID, "-v", ready=False)
    wait_for(lambda: "Target device not found" in proxy.log(), 10, "the proxy to look for it")
    proxy.send_signal(signal.SIGINT)
    assert proxy.wait_exit(EXIT_TIMEOUT) is not None, "still running after one SIGINT"


def test_signal_during_injection(pair, hid_target, start_proxy, open_hid, tmp_path):
    """Stopping a proxy that is changing reports doesn't crash it. It used to
    when a report came at the wrong moment, about one time in three."""
    rules = tmp_path / "injection.json"
    # The disabled rules make the proxy work longer on each report. Without
    # them, the crash hardly ever happened under TCG.
    rules.write_text(json.dumps({"int": [{"ep_address": 81, "enable": False}] * 300 + [
        {"ep_address": 81, "enable": True, "operations": [{"type": "negate", "offset": 1}]}]}))
    send_reports = "import os, time\nwhile os.write(1, bytes(64)): time.sleep(0.0005)"
    statuses = []
    for _ in range(4):
        proxy = start_proxy(HID_VID, HID_PID, "--injection_file", str(rules))
        hid = open_hid()
        device = subprocess.Popen([sys.executable, "-c", send_reports], stdout=hid.wfd)
        try:
            for _ in range(100):
                hid.ep_in.read(64, timeout=5000)
            proxy.send_signal(signal.SIGINT)
            statuses.append(proxy.wait_exit(EXIT_TIMEOUT))
        finally:
            device.kill()
            device.wait()
        proxy.stop()
        wait_for(lambda: not os.path.exists(pair.copy_sysfs), 10, "the copy to leave")
    assert statuses == [0] * len(statuses)


def test_unplug_stops_proxy(hid_target, start_proxy):
    """Unplugging the target makes the proxy exit, with status 0. A script
    that runs the proxy goes on."""
    script = start_proxy(HID_VID, HID_PID, wrapper=True)
    hid_target.unbind()
    status = script.wait_exit(EXIT_TIMEOUT)
    assert status == 0, (
        (f"exit status {status}" if status is not None else
         f"still running {EXIT_TIMEOUT} s after the unplug") +
        f"\n--- proxy log tail ---\n{script.tail()}")


@pytest.mark.skipif(not os.path.exists("/run/udev/control"),
                    reason="libusb learns from udevd that another device has left")
def test_other_device_leaves(pair, hid_target, start_proxy):
    """The proxy goes on when another device with the target's VID:PID leaves.
    Here it is the copy, which the host disconnects."""
    proxy = start_proxy(HID_VID, HID_PID, hide_others=False)
    subprocess.run(["udevadm", "settle", "--timeout=30"], check=True)  # libusb knows the copy now
    write(f"/sys/class/udc/{pair.copy_udc}/soft_connect", "disconnect")
    wait_for(lambda: not os.path.exists(pair.copy_sysfs), 10, "the copy to leave")
    status = proxy.wait_exit(2)
    assert status is None, f"exit status {status}\n--- proxy log tail ---\n{proxy.tail()}"


def test_reset_changes_target(pair, hid_target, start_proxy):
    """A target that comes back from a reset as a new device ends the proxy,
    with status 0. The stop signal then arrives during the reset."""
    proxy = start_proxy(HID_VID, HID_PID)
    # The kernel enumerates a device anew if a reset changes its descriptor.
    write(f"{hid_target.path}/bcdDevice", "0x0200")
    with contextlib.suppress(usb.core.USBError):  # the copy leaves with the proxy
        find_device(pair.copy_bus, HID_VID, HID_PID).reset()
    status = proxy.wait_exit(EXIT_TIMEOUT)
    assert status == 0, f"exit status {status}\n--- proxy log tail ---\n{proxy.tail()}"


def test_replug_new_proxy(pair, hid_target, start_proxy, open_hid):
    """After an unplug and replug, a new proxy brings the device back, and
    data flows both ways."""
    first = start_proxy(HID_VID, HID_PID)
    hid_target.unbind()
    first.wait_exit(EXIT_TIMEOUT)  # test_unplug_stops_proxy checks this part
    first.stop()
    pair.wait_empty()

    pair.plug(hid_target)
    start_proxy(HID_VID, HID_PID)
    hid = open_hid()

    out = pattern(32, seed=1)
    hid.ep_out.write(out, timeout=2000)
    assert read_packets(hid.rfd, len(out), 1.0) == [out]
    report = pattern(64, seed=2)
    os.write(hid.wfd, report)
    assert read_in(hid.ep_in, 64, 1.0) == report
