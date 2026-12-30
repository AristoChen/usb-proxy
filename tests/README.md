# usb-proxy end-to-end tests

These tests run usb-proxy against virtual USB devices, so no hardware is
needed. They run inside a QEMU VM, locally and in CI, or directly on a Linux
machine as root.

## How it works

Each test uses a pair of `dummy_hcd` instances. Every `dummy_udc.K` is
looped back to `dummy_hcd.K`, whose bus has a single port.

```
configfs gadget (the "real" device)    device side: e.g. /dev/hidgN
   | bound to dummy_udc.1, appears on dummy_hcd.1's bus
usb-proxy                              libusb in, raw-gadget out
   | serves the copy on dummy_udc.0, which appears on dummy_hcd.0's bus
pytest + pyusb                         plays the host application
```

The fixtures in `conftest.py` (built on `vusb.py`) do the plumbing:

- `pair`: a free dummy_hcd pair, locked with `flock`. Booting with a larger
  `dummy_hcd.num` would let tests run in parallel; for now they run one at
  a time.
- `make_gadget`: configfs gadgets, all removed at teardown. `pair.plug()`
  binds one as the target and waits until the host has configured it.
- `start_proxy`: starts usb-proxy and waits until the host has configured
  the copy and the proxy log says `process_eps done`. No fixed sleeps.
  Every proxy is killed at teardown.
- `hid_target`, `open_hid`: the 64-byte HID device from PR #37, and pyusb
  handles on its copy plus its device side, `/dev/hidgN`.

Things the fixtures take care of:

- Each proxy runs in its own session, so that a test can kill its whole
  process group.
- The copy has the same VID:PID as the target, on the same machine. Each
  proxy runs in a private mount namespace in which tmpfs hides every other
  dummy_hcd bus (`/sys/devices/platform/dummy_hcd.K` and
  `/dev/bus/usb/NNN`), except in `test_other_device_leaves`.
- The guest's own drivers (usbhid, usb-storage, ...) bind to the copy.
  `claim()` detaches them before pyusb claims an interface.
- libusb learns from udevd, and so with a delay, about devices that appear
  after `libusb_init()`. `find_device()` gives pyusb a fresh libusb context
  each time. The proxy needs nothing special: each one is a new process
  that starts after its target exists, and libusb reports its device
  leaving through the usbfs fd.
- The VM runs udevd without the host's rules, which could touch the test
  devices.
- Every wait has a timeout. A test body that still runs after
  `USB_PROXY_TEST_TIMEOUT` seconds (default 120) fails; fixture setup and
  teardown rely on their own waits. Calls that can block in the kernel
  with no timeout of their own (O_DIRECT I/O on the copy's disk, usbtest's
  queued control requests) run in a child process. When one overruns, the
  test kills the proxy, which fails the I/O it waits for; a wait that even
  that can't end is left to the VM's own timeout.

## Running in QEMU

This is what CI does. It needs no root.

```shell
make
tests/vm/run.sh                    # the whole suite
tests/vm/run.sh -k interrupt       # arguments go to pytest
USB_PROXY=/path/to/usb-proxy tests/vm/run.sh   # test another build
```

`run.sh` builds what is missing, boots the VM, and exits with the suite's
status. The first run downloads and builds Linux 6.18.62 into
`~/.cache/usb-proxy-vm`; later runs reuse it until `kernel.config` or
`build-kernel.sh` changes. It uses KVM when `/dev/kvm` is usable, and TCG
otherwise. The suite takes about 4 minutes under KVM.

Host packages (Ubuntu 24.04): `qemu-system-x86 build-essential flex bison
bc curl pkg-config libelf-dev libusb-1.0-0-dev libjsoncpp-dev python3-pytest
python3-usb`, plus `iproute2`, `iputils-ping` and `udev`, which most systems
have. Instead of `python3-pytest` and `python3-usb`, a venv works: set
`PYTHON` to its `python`. With `liblua5.4-dev` installed, `make` builds
usb-proxy with Lua and the Lua injection test runs too.

The guest's root is the host's `/`, shared read-only over 9p, so it runs the
host's own python3, pytest, pyusb, `cc`, `ip`, `ping` and udevd. Its `/tmp` is a
tmpfs. Results go to a writable share, `tests/vm/results/`, which each run
empties first:

| File | Content |
|---|---|
| `status` | pytest's exit status. `run.sh` fails if it is missing (guest crash or timeout). |
| `junit.xml` | per-test results |
| `proxy-logs/<test>.log` | each proxy's output, line-buffered |
| `console.log` | the VM's serial console |
| `dmesg.txt` | the guest kernel log |
| `usb-proxy` | the binary that was tested |

Environment variables: `USB_PROXY`, `PYTHON`, `USB_PROXY_VM_CACHE` (build
cache), `VM_TIMEOUT` (default 1800 s), `USB_PROXY_TEST_TIMEOUT`.

## Running directly as root

On a Linux machine whose kernel has dummy_hcd (Ubuntu's stock kernels
don't), raw_gadget and libcomposite:

```shell
sudo modprobe dummy_hcd num=2
sudo modprobe raw_gadget
sudo modprobe libcomposite
sudo modprobe usbtest              # for test_usbtest.py
make
sudo python3 -m pytest tests
```

This uses the system libusb and needs configfs mounted at
`/sys/kernel/config`. Proxy logs go to `/tmp/usb-proxy-tests/proxy-logs`
(`USB_PROXY_TEST_RESULTS` changes that). Desktop services that react to new
USB devices, like NetworkManager on the NCM and ECM links, can get in the
way.

## Tests

| File | What it checks |
|---|---|
| `test_descriptors.py` | The copy has the target's device and configuration descriptors and strings, and its speed, for the HID device at high speed, with `bInterval` 4, 1 and 17, which is not valid there, and at full speed, and for a composite one (HID, NCM, mass storage). The composite one turns on WebUSB, so it also has a BOS, and the copy must have the same one. On a kernel whose configfs lacks WebUSB, neither device has a BOS, and the test only checks that the copy has none either. The JUnit property `composite_bos_coverage` says which of the two ran. A string descriptor of 64 bytes arrives within 1 s when the host asks for it with `wLength` 255, as hosts do. When the host asks for 64 bytes, no empty packet follows it. |
| `test_control.py` | Control transfers of 4096 bytes get through both ways. An OUT request with a longer data stage, up to 65535 bytes, gets a stall, because neither usb-proxy's ep0 buffer nor libusb can take it, and so does a request for a configuration, interface or altsetting that the descriptors don't have. An IN request without data gets through. Ep0 works after each of these, and after the host takes a request back or resets the copy while the proxy handles it. |
| `test_odd_devices.py` | Targets that the test kernel's configfs can't make, served by `raw_device.py` through raw-gadget. A device without string descriptors works, and so does one with a gap in its interface numbers, or with an isochronous endpoint of size 0. When the UDC refuses an endpoint of altsetting 0, the others work. When the host asks for another altsetting with such an endpoint, it gets a stall at once, and the one that it has still works. All this about endpoints also holds with `--auto_remap_endpoints`, which does not replace an altsetting that the UDC can host, but one of a camera that needs several packets per microframe. It gives each of 30 endpoints its own address, and those that fit nowhere take no place from the others. A full-speed target with isochronous endpoints: behind a full-speed copy their `bInterval` stays, and behind a high-speed one it is converted, 4 to 7, while that of a bulk endpoint stays. |
| `test_interrupt.py` | Interrupt OUT sends of 32, 100, 64, 16, 128 and 8 bytes reach the device within 1 s as the same packets. An idle interrupt IN endpoint yields no packets for 4 s. A 64-byte IN report arrives intact, also if the HID function is in a second configuration and the host switches to it. While the host does not poll, the proxy queues only as many IN reports as the host polls for in 4 ms, and at least one. The host polls the copy twice as often as the target is polled, so that is eight of the high-speed target, and of a full-speed one, one with `bInterval` 10 or 32 and four with `bInterval` 2. |
| `test_picky_udc.py` | `picky_udc.c`, preloaded into the proxy, makes dummy_hcd refuse what other UDCs do. The proxy repeats a transfer that the UDC gives back when the host clears a halt. Reports that the device sends while the host sleeps arrive after it wakes up, and few transfers are tried meanwhile. The copy also works after a host that slept resets it. A thread that only starts its transfer after the proxy's signal to stop still stops. |
| `test_exit.py` | One SIGINT, or one SIGTERM, stops the proxy within 5 s with status 0, also while it injects. One SIGINT stops a proxy that still waits for its device. Unplugging the target ends the proxy with status 0, but not a script that runs it. So does a reset after which the target comes back as a new device. The proxy goes on when another device with the target's VID:PID leaves (skipped without udevd). After a replug, a new proxy brings the device back. |
| `test_bulk.py` | An f_loopback target echoes bulk transfers of 100 bytes to 64 KiB intact, including ones that end on a full packet, with and without a ZLP. A full-speed target, whose packets hold 64 bytes, echoes them behind a full-speed copy. When the target takes no data for 8 s, the host is held back, and no packet is lost, repeated or reordered. The host can switch between configurations with one and two interfaces, and each interface then echoes. |
| `test_mass_storage.py` | O_DIRECT writes of 512 B, 4 KiB, 8 KiB and 64 KiB through usb-storage reach the target's backing file, and O_DIRECT reads return them. |
| `test_network.py` | NCM and ECM, each end of the link in its own network namespace: the host driver's switch to altsetting 1 goes through, pings of 56, 982 and 1472 bytes get through, 4 MiB each way over TCP arrive with the right SHA-256, and the link works again after the host driver is unbound and bound. |
| `test_injection.py` | The README's injection examples on a boot mouse: pattern replacement, operations, rule order, and a Lua script (skipped if usb-proxy was built without Lua). An `ep_address` may be a number or a string. Control rules on a SourceSink target: the README's rule changes a product name, and so do rules for a name of the same length, a shorter one, and a longer one that contains the old one, of which the host gets as much as it asks for. A `modify` rule changes OUT data, also to a longer one, and a Lua script runs for a request without data too. `ignore` rules give the host an ack, or a reply without data, for requests that the device does not get, among them SET_INTERFACE. `stall` rules stall an IN request, an OUT request and SET_INTERFACE. The host can go on after both. At startup, usb-proxy prints what the rules match, and it exits with status 1 if a value is not valid. |
| `test_full_speed.py` | A full-speed target: its copy runs at full speed, and interrupt data gets through both ways. The copy of a low-speed target runs at full speed too. The copy's interrupt OUT endpoint has the target's `bInterval`, and its IN endpoint half of the period at which the target is polled: 10, which is polled every 8 ms, becomes 4, and 1 stays. When the UDC can't run at full speed, the copy runs at high speed and works as well; `picky_udc.c` makes dummy_hcd refuse full speed, or run at high speed all the same. The `bInterval` of the OUT endpoint is then converted from 7 on: 10 ms becomes 7, which is 8 ms at high speed, and 5 stays. That of the IN endpoint becomes 6, which is 4 ms. |
| `test_usbtest.py` | The kernel's usbtest driver against a SourceSink target (0525:a4a0): bulk writes and reads, scatter-gather, chapter 9 requests, queued control requests, halt, and control writes and reads. Skipped only if the kernel has no usbtest driver; if the driver doesn't bind to the copy, the test fails. |
| `test_reconnect.py` | The host side disconnects the copy and connects it again (`soft_connect` on its UDC) while the proxy runs; afterwards data gets through both ways. |

### What usb-proxy changes on purpose

`test_descriptors.py` allows exactly these differences between the target
and its copy:

- The `bInterval` of an interrupt IN endpoint is smaller than the target's,
  so that the host polls the copy twice as often as the target is polled:
  one less at high speed, and half of the target's period at full speed.
  1 stays.
- If the UDC can't run at full speed, the copy of a full-speed or low-speed
  device runs at high speed, and a `bInterval` of 7 or more of its interrupt
  endpoints is converted. dummy_udc can, so `test_descriptors.py` sees no
  change there, and `test_full_speed.py` checks the conversion.
- `bMaxPacketSize0` is raised to 64 (`bmaxpacketsize0_must_greater_than_64`,
  on by default). dummy_udc's ep0 is always 64, so the tests can't see it.

`--auto_remap_endpoints` rewrites more, but it is off by default, and only
`test_odd_devices.py` and `test_full_speed.py` use it.

### Expected failures

Known usb-proxy bugs are marked `xfail(strict=True)`: once one is fixed,
the test passes unexpectedly, which fails the run until the marker is
removed. At present there is none.

usbtest ends every bulk OUT transfer with a ZLP, so `test_usbtest.py`
doesn't cover transfers that end on a full packet; `test_bulk.py` does.

Two kernel bugs show up as well, not usb-proxy's:

- In Linux 6.18, a dummy_hcd UDC never takes an ep0 request again after
  `soft_connect` disconnect and connect: `dummy_udc_stop()` clears
  `ints_enabled` and nothing sets it again. `test_reconnect.py` first tries
  that on the target alone, and marks itself xfail if the kernel fails. On a
  fixed kernel it runs in full.
- f_ncm flushes a partly filled NTB from a timer, and if all its USB
  requests are busy when the timer fires, the NTB waits until more traffic
  fills it. usb-proxy reads IN data one packet per transfer, which keeps the
  target's requests busy, and a TCP stream to the host stalled on its last
  segments. `test_network.py` gives the target more requests (`qmult` 50)
  than the receiver's window (64 KiB `SO_RCVBUF`) can keep in flight.

To check that a test catches the bug it is meant to catch, run it against
an older build, e.g. main before PR #37:

```shell
mkdir /tmp/old && git archive a08301d | tar -x -C /tmp/old && make -C /tmp/old
USB_PROXY=/tmp/old/usb-proxy tests/vm/run.sh
```

Failures there include `test_signal_stops_proxy` and the unplug test (the
proxy hangs on exit), `test_interrupt_out[64]`, `[128]` and the full-speed
data test (a full interrupt packet waits in the proxy), and
`test_interrupt_in_idle` (an idle endpoint yields a ZLP per second).
`run.sh` copies the binary into the results, so it can live anywhere,
including `/tmp`.

## Out of scope

- Isochronous transfers: dummy_hcd fails every isochronous URB.
- Real polling timing: dummy_hcd ignores `bInterval` for interrupt
  endpoints.
- Controller quirks (dwc2, musb): dummy_hcd doesn't have them, and
  `picky_udc.c` adds only a few.
