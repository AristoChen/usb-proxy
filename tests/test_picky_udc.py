"""UDCs refuse things that dummy_hcd accepts. picky_udc.c, preloaded into the
proxy, adds some of that."""

import os
import subprocess
import time

import pytest

from vusb import HID_PID, HID_VID, REPO, find_device, pattern, read_in, read_packets, wait_for

SUSPENDED = "picky_udc: Resource temporarily unavailable"  # EAGAIN
PORT_SUSPEND = 2


@pytest.fixture(scope="module")
def picky_udc(tmp_path_factory):
    library = str(tmp_path_factory.mktemp("picky_udc") / "picky_udc.so")
    subprocess.run(["cc", "-shared", "-fPIC", "-o", library, f"{REPO}/tests/picky_udc.c"],
                   check=True)
    return library


def suspend(pair, proxy):
    """The host suspends the copy. Returns its root hub, for resume()."""
    hub = find_device(pair.copy_bus, 0x1D6B, 0x0002)
    hub.ctrl_transfer(0x23, 3, PORT_SUSPEND, 1)  # SET_FEATURE on port 1
    wait_for(lambda: "event: suspend" in proxy.log(), 5, "the copy to be suspended")
    return hub


def resume(hub):
    hub.ctrl_transfer(0x23, 1, PORT_SUSPEND, 1)  # CLEAR_FEATURE
    wait_for(lambda: not hub.ctrl_transfer(0xA3, 0, 0, 1, 4)[0] & 1 << PORT_SUSPEND,  # GET_STATUS
             5, "the copy to resume")


def send_reports(hid, seed):
    """The device sends three reports."""
    reports = [pattern(64, seed + i) for i in range(3)]
    for report in reports:
        os.write(hid.wfd, report)
    return reports


def check_reports(hid, reports):
    """The host gets these reports, and no others. Then the other direction."""
    assert [read_in(hid.ep_in, 64, 2) for _ in reports] == reports
    assert read_in(hid.ep_in, 64, 0.2) == b""
    for report in reports:
        hid.ep_out.write(report, timeout=2000)
    assert read_packets(hid.rfd, 3 * 64, 2) == reports


def test_transfer_given_back(hid_target, start_proxy, open_hid, picky_udc):
    """The proxy repeats a transfer that the UDC gives back undone."""
    start_proxy(HID_VID, HID_PID, preload=picky_udc)
    hid = open_hid()
    check_reports(hid, send_reports(hid, seed=1))


def test_host_sleeps(pair, hid_target, start_proxy, open_hid, picky_udc):
    """Reports that the device sends while the host sleeps arrive when it
    wakes up. Raw Gadget logs every refused transfer as a kernel error, so
    the proxy must not try all the time."""
    proxy = start_proxy(HID_VID, HID_PID, preload=picky_udc)
    hid = open_hid()
    hub = suspend(pair, proxy)
    reports = send_reports(hid, seed=1)
    time.sleep(1)
    assert 1 <= proxy.log().count(SUSPENDED) <= 5
    resume(hub)
    check_reports(hid, reports)


def test_host_resets_after_sleep(pair, hid_target, start_proxy, open_hid, picky_udc):
    """A host can also reset the copy instead of resuming it."""
    proxy = start_proxy(HID_VID, HID_PID, preload=picky_udc)
    hid = open_hid()
    suspend(pair, proxy)
    send_reports(hid, seed=1)
    wait_for(lambda: SUSPENDED in proxy.log(), 5, "a report to be refused")
    hid.dev.reset()
    check_reports(hid, send_reports(hid, seed=4))


def test_transfer_after_signal(pair, hid_target, start_proxy, picky_udc, monkeypatch):
    """The proxy also stops a thread that only starts its transfer after the
    signal to stop."""
    monkeypatch.setenv("LATE_TRANSFERS", "1")
    start_proxy(HID_VID, HID_PID, preload=picky_udc)
    dev = find_device(pair.copy_bus, HID_VID, HID_PID)
    dev.ctrl_transfer(0x00, 9, 1, 0, timeout=4000)  # SET_CONFIGURATION
