"""Virtual USB plumbing for the usb-proxy tests: dummy_hcd pairs, configfs
gadgets and the proxy process. conftest.py turns these into fixtures with
guaranteed teardown. tests/README.md explains the topology."""

import errno
import glob
import os
import re
import select
import shlex
import signal
import subprocess
import tempfile
import time
import types

import usb.backend.libusb1
import usb.core
import usb.util

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROXY = os.environ.get("USB_PROXY", os.path.join(REPO, "usb-proxy"))
RESULTS = os.environ.get("USB_PROXY_TEST_RESULTS",
                         os.path.join(tempfile.gettempdir(), "usb-proxy-tests"))
CONFIGFS = "/sys/kernel/config/usb_gadget"

# The HID device from PR #37: vendor page, one 64-byte Input and one 64-byte
# Output report, no report IDs.
HID_VID, HID_PID = 0x1781, 0x0E39
HID_REPORT_DESC = bytes([
    0x06, 0x00, 0xFF, 0x09, 0x01, 0xA1, 0x01,
    0x15, 0x00, 0x26, 0xFF, 0x00, 0x75, 0x08,
    0x95, 0x40, 0x09, 0x01, 0x81, 0x02,
    0x95, 0x40, 0x09, 0x01, 0x91, 0x02,
    0xC0])


def read(path):
    with open(path) as f:
        return f.read().strip()


def write(path, value):
    with open(path, "wb" if isinstance(value, bytes) else "w") as f:
        f.write(value)


def wait_for(predicate, timeout, what, step=0.02):
    """Poll until predicate() is true and return its value, or raise
    TimeoutError naming `what`."""
    end = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= end:
            raise TimeoutError(f"timed out after {timeout} s waiting for {what}")
        time.sleep(step)


def pattern(n, seed):
    """n bytes that differ from one test payload to the next."""
    return bytes((i * 7 + seed) & 0xFF for i in range(n))


def bus_number(hcd):
    """USB bus number of a dummy_hcd instance, e.g. dummy_hcd.0 -> 1."""
    for name in os.listdir(f"/sys/devices/platform/{hcd}"):
        m = re.fullmatch(r"usb(\d+)", name)
        if m:
            return int(m.group(1))
    raise RuntimeError(f"no USB bus under {hcd}")


def configured(sysfs_dev):
    try:
        return read(f"{sysfs_dev}/bConfigurationValue") not in ("", "0")
    except OSError:
        return False


class Pair:
    """Two dummy_hcd instances. Each dummy_udc.K is looped back to
    dummy_hcd.K, whose bus has one port, so its device is always <bus>-1.

    The target gadget (the "real" device) is bound to dummy_udc.<2i+1> and
    shows up on dummy_hcd.<2i+1>'s bus, where the proxy opens it. The proxy
    serves its copy through raw-gadget on dummy_udc.<2i>, so the copy shows
    up on dummy_hcd.<2i>'s bus, where the tests drive it."""

    def __init__(self, index):
        self.index = index
        self.copy_udc = f"dummy_udc.{2 * index}"
        self.target_udc = f"dummy_udc.{2 * index + 1}"
        self.copy_hcd = f"dummy_hcd.{2 * index}"
        self.target_hcd = f"dummy_hcd.{2 * index + 1}"
        self.copy_bus = bus_number(self.copy_hcd)
        self.target_bus = bus_number(self.target_hcd)
        self.copy_sysfs = f"/sys/bus/usb/devices/{self.copy_bus}-1"
        self.target_sysfs = f"/sys/bus/usb/devices/{self.target_bus}-1"

    def wait_empty(self, timeout=10):
        wait_for(lambda: not (os.path.exists(self.copy_sysfs) or
                              os.path.exists(self.target_sysfs)),
                 timeout, f"buses {self.copy_bus} and {self.target_bus} to be empty")

    def plug(self, gadget):
        """Bind gadget as the target and wait until the host has configured
        it."""
        gadget.bind(self.target_udc)
        wait_for(lambda: configured(self.target_sysfs), 10, "the target to be configured")


class Gadget:
    """A configfs gadget. remove() undoes all of it."""

    def __init__(self, name, vid, pid, product, max_speed=None):
        self.path = f"{CONFIGFS}/{name}"
        os.mkdir(self.path)
        write(f"{self.path}/idVendor", f"0x{vid:04x}")
        write(f"{self.path}/idProduct", f"0x{pid:04x}")
        if max_speed:
            write(f"{self.path}/max_speed", max_speed)
        os.mkdir(f"{self.path}/strings/0x409")
        write(f"{self.path}/strings/0x409/manufacturer", "usb-proxy tests")
        write(f"{self.path}/strings/0x409/product", product)
        write(f"{self.path}/strings/0x409/serialnumber", f"{vid:04x}{pid:04x}")

    def function(self, name, config=1, **attrs):
        """Create functions/<name> (e.g. "hid.usb0"), set its attributes in
        order, and add it to a configuration. Returns its directory."""
        func = f"{self.path}/functions/{name}"
        os.mkdir(func)
        for attr, value in attrs.items():
            write(f"{func}/{attr}", value)
        config_dir = f"{self.path}/configs/c.{config}"
        if not os.path.isdir(config_dir):
            os.mkdir(config_dir)
            write(f"{config_dir}/MaxPower", "100")
        os.symlink(func, f"{config_dir}/{name}")
        return func

    def bind(self, udc):
        write(f"{self.path}/UDC", udc)

    def unbind(self):
        """Unplug: detach from the UDC, as if the cable were pulled."""
        if read(f"{self.path}/UDC"):
            write(f"{self.path}/UDC", "\n")

    def remove(self):
        self.unbind()
        for config in glob.glob(f"{self.path}/configs/*"):
            for entry in os.listdir(config):
                if os.path.islink(f"{config}/{entry}"):
                    os.unlink(f"{config}/{entry}")
            os.rmdir(config)
        for func in os.listdir(f"{self.path}/functions"):
            os.rmdir(f"{self.path}/functions/{func}")
        os.rmdir(f"{self.path}/strings/0x409")
        os.rmdir(self.path)


def char_dev(function_dir):
    """The /dev node of a configfs function, like f_hid's /dev/hidgN."""
    majmin = read(f"{function_dir}/dev")
    with open(f"/sys/dev/char/{majmin}/uevent") as f:
        for line in f:
            if line.startswith("DEVNAME="):
                return "/dev/" + line.split("=", 1)[1].strip()
    raise RuntimeError(f"no device node for {function_dir}")


class Proxy:
    """usb-proxy serving `pair`'s target as a copy on pair.copy_udc.

    It runs in its own session, so that stop() can kill the whole process
    group, and in a private mount namespace that hides every dummy_hcd bus
    except the target's, unless hide_others=False: the copy has the target's
    VID:PID, and libusb must not open it. With wrapper=True, .proc is a shell
    script that runs the proxy, and that exits with status 130 if a SIGINT
    reaches it too. preload is a library for LD_PRELOAD."""

    def __init__(self, pair, vid, pid, args, log_path, hide_others=True, wrapper=False,
                 preload=None):
        self.pair = pair
        self.log_path = log_path
        hide = []
        for hcd in sorted(glob.glob("/sys/devices/platform/dummy_hcd.*")):
            if hide_others and os.path.basename(hcd) != pair.target_hcd:
                bus = bus_number(os.path.basename(hcd))
                hide += [hcd, f"/dev/bus/usb/{bus:03d}"]
        mounts = "".join(f"mount -t tmpfs none {shlex.quote(p)} && " for p in hide)
        run = 'trap "exit 130" INT && "$@"' if wrapper else 'exec "$@"'
        cmd = ["unshare", "--mount", "--propagation", "private",
               "sh", "-c", mounts + run, "sh",
               # Line-buffered, so the log survives a kill.
               "stdbuf", "-oL", "-eL", PROXY,
               "--device", pair.copy_udc, "--driver", "dummy_udc",
               "--vendor_id", f"{vid:04x}", "--product_id", f"{pid:04x}", *args]
        env = dict(os.environ, LD_PRELOAD=preload) if preload else None
        with open(log_path, "wb") as log:
            self.proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                         cwd=tempfile.gettempdir(),
                                         env=env,
                                         start_new_session=True)

    def log(self):
        while True:
            try:
                with open(self.log_path, errors="replace") as f:
                    return f.read()
            except OSError as e:
                if e.errno != errno.ENODATA:  # from 9p, if the log grows meanwhile
                    raise

    def tail(self, lines=30):
        return "".join(self.log().splitlines(keepends=True)[-lines:])

    def wait_ready(self, timeout=30):
        """Wait until the host has configured the copy and the proxy has
        started the endpoint threads for it."""
        try:
            wait_for(lambda: self.proc.poll() is not None or configured(self.pair.copy_sysfs),
                     timeout, "the copy to be configured")
            if self.proc.poll() is None:
                wait_for(lambda: "process_eps done" in self.log(), 5,
                         '"process_eps done" in the proxy log')
        except TimeoutError as e:
            raise AssertionError(f"{e}\n--- proxy log tail ---\n{self.tail()}") from None
        if self.proc.poll() is not None:
            raise AssertionError(f"usb-proxy exited with status {self.proc.returncode}"
                                 f"\n--- proxy log tail ---\n{self.tail()}")

    def send_signal(self, sig):
        os.kill(self.proc.pid, sig)

    def wait_exit(self, timeout):
        """The exit status, or None if it is still running after `timeout` s."""
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self, timeout=30):
        """Kill the proxy and reap it. A process stuck in an uninterruptible
        kernel wait survives SIGKILL, so give up after `timeout` s."""
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"usb-proxy still running {timeout} s after SIGKILL") from None


def stop_child(child, proxy):
    """Stop a child process that overran, or whose test was interrupted,
    while it waits on the copy. Stopping the proxy unplugs the copy, which
    completes the I/O the child waits for; whatever happens there, the child
    is then killed and reaped. Every wait is bounded. Returns what
    happened, for a failure message."""
    notes = []
    try:
        proxy.stop()
    except Exception as e:
        notes.append(f"stopping the proxy failed: {e}")
    finally:
        child.kill()
        try:
            child.communicate(timeout=30)
            notes.append("the child was reaped after the proxy stop and SIGKILL")
        except subprocess.TimeoutExpired:
            notes.append("the child was still blocked 30 s after the proxy stop and SIGKILL")
    return "; ".join(notes)


_backends = []


def backend():
    """A pyusb backend with a libusb context of its own. The system libusb
    learns from udevd, so late or never, about devices that appear after
    libusb_init(), and every test's copy is new. pyusb shares one context
    per process, so this uses its private _LibUSB class, the same in pyusb
    1.2.1 and 1.3.1. The contexts stay until exit: pyusb frees a context
    before its device, and libusb can crash on that if the device has left."""
    assert usb.backend.libusb1.get_backend(), "pyusb cannot load libusb"
    _backends.append(usb.backend.libusb1._LibUSB(usb.backend.libusb1._lib))
    return _backends[-1]


def find_device(bus, vid, pid):
    dev = usb.core.find(backend=backend(), custom_match=lambda d:
                        d.bus == bus and d.idVendor == vid and d.idProduct == pid)
    assert dev, f"no {vid:04x}:{pid:04x} on bus {bus}"
    return dev


def claim(dev, interface):
    """Claim an interface of the copy, taking it from the guest's own driver
    (usbhid, usb-storage, ...) if one has bound to it."""
    if dev.is_kernel_driver_active(interface):
        dev.detach_kernel_driver(interface)
    usb.util.claim_interface(dev, interface)


def open_copy(bus, vid, pid, interface=0):
    """The copy through pyusb, with `interface` claimed: .dev, and .ep_in
    and .ep_out, the interface's first IN and OUT endpoints."""
    dev = find_device(bus, vid, pid)
    claim(dev, interface)
    intf = dev.get_active_configuration()[(interface, 0)]

    def first(direction):
        return usb.util.find_descriptor(intf, custom_match=lambda e:
                                        usb.util.endpoint_direction(e.bEndpointAddress) == direction)

    return types.SimpleNamespace(dev=dev, ep_in=first(usb.util.ENDPOINT_IN),
                                 ep_out=first(usb.util.ENDPOINT_OUT))


def endpoint(sysfs_intf, ep_type, direction):
    """(bEndpointAddress, bInterval) of an interface's first ep_type
    ("Interrupt", "Bulk") endpoint going direction ("in", "out"), as the
    host read them at enumeration."""
    for ep in sorted(glob.glob(f"{sysfs_intf}/ep_*")):
        if read(f"{ep}/type") == ep_type and read(f"{ep}/direction") == direction:
            return (int(read(f"{ep}/bEndpointAddress"), 16),
                    int(read(f"{ep}/bInterval"), 16))
    raise RuntimeError(f"no {ep_type} {direction} endpoint in {sysfs_intf}")


def read_packets(fd, nbytes, timeout, quiet=0.2):
    """Read packets from the non-blocking fd until nbytes have arrived or
    `timeout` s have passed, then for `quiet` s more to catch any extras."""
    packets, total = [], 0
    end = time.monotonic() + timeout
    while (left := end - time.monotonic()) > 0:
        if not select.select([fd], [], [], left)[0]:
            break
        try:
            data = os.read(fd, 4096)
        except BlockingIOError:
            continue
        packets.append(data)
        total += len(data)
        if total >= nbytes:
            end = min(end, time.monotonic() + quiet)
    return packets


def read_in(ep, size, timeout):
    """The first non-empty packet from the IN endpoint ep within `timeout`
    s, or b"". Zero-length packets are skipped; test_interrupt_in_idle is
    the test that counts them."""
    end = time.monotonic() + timeout
    while (left := end - time.monotonic()) > 0:
        try:
            packet = bytes(ep.read(size, timeout=max(1, int(left * 1000))))
        except usb.core.USBTimeoutError:
            break
        if packet:
            return packet
    return b""
