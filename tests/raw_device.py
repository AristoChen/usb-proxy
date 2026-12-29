"""A USB device made of any descriptors, for targets that the test kernel's
configfs can't make. It runs on raw-gadget until it is killed:

    raw_device.py UDC DEVICE CONFIGURATION REPORT [SPEED]    (descriptors in hex)

SPEED is 02 for full speed. The default is high speed.

It has no strings. It answers GET_DESCRIPTOR, accepts every request without
data, and stalls the rest. Its interrupt IN endpoints keep sending 64 times
their own address. The other endpoints are idle."""

import fcntl
import os
import struct
import sys
import threading
import time


def ioc(direction, number, size):
    return direction << 30 | size << 16 | ord("U") << 8 | number


# include/uapi/linux/usb/raw_gadget.h
INIT, RUN, EVENT_FETCH = ioc(1, 0, 257), ioc(0, 1, 0), ioc(2, 2, 8)
EP0_WRITE, EP0_READ, EP0_STALL = ioc(1, 3, 8), ioc(3, 4, 8), ioc(0, 12, 0)
EP_ENABLE, EP_WRITE = ioc(1, 5, 9), ioc(1, 7, 8)
EVENT_CONTROL = 2

GET_DESCRIPTOR, SET_CONFIGURATION = 6, 9
ENDPOINT, ISOCHRONOUS, INTERRUPT = 5, 1, 3
HIGH_SPEED = 3


def send(fd, endpoint, address):
    while True:
        try:
            fcntl.ioctl(fd, EP_WRITE, struct.pack("HHI", endpoint, 0, 64) + bytes([address] * 64))
        except OSError:  # the host has reset the device
            time.sleep(0.01)


def main(udc, device, config, report, speed=bytes([HIGH_SPEED])):
    replies = {(0x80, 0x0100): device, (0x80, 0x0200): config, (0x81, 0x2200): report}

    endpoints, offset = [], 0
    while offset < len(config):
        descriptor = config[offset:offset + config[offset]]
        # dummy_hcd has no isochronous endpoints.
        if descriptor[1] == ENDPOINT and descriptor[3] & 3 != ISOCHRONOUS:
            endpoints.append(descriptor.ljust(9, b"\0"))
        offset += len(descriptor)

    fd = os.open("/dev/raw-gadget", os.O_RDWR)
    fcntl.ioctl(fd, INIT, struct.pack("128s128sB", b"dummy_udc", udc.encode(), speed[0]))
    fcntl.ioctl(fd, RUN)
    while True:
        event = fcntl.ioctl(fd, EVENT_FETCH, struct.pack("II8x", 0, 8))
        kind, _, request_type, request, value, _, length = struct.unpack("<IIBBHHH", event)
        if kind != EVENT_CONTROL:
            continue
        reply = replies.get((request_type, value)) if request == GET_DESCRIPTOR else None
        try:
            if reply:
                data = reply[:length]
                fcntl.ioctl(fd, EP0_WRITE, struct.pack("HHI", 0, 0, len(data)) + data)
            elif length == 0:
                if (request_type, request) == (0, SET_CONFIGURATION):
                    while endpoints:  # they stay enabled across resets
                        descriptor = endpoints.pop()
                        # Only for a mutable buffer, ioctl() returns the endpoint's number.
                        endpoint = fcntl.ioctl(fd, EP_ENABLE, bytearray(descriptor))
                        if descriptor[2] & 0x80 and descriptor[3] == INTERRUPT:
                            threading.Thread(target=send, args=(fd, endpoint, descriptor[2]),
                                             daemon=True).start()
                fcntl.ioctl(fd, EP0_READ, bytes(8))
            else:
                fcntl.ioctl(fd, EP0_STALL)
        except OSError as e:  # the host gave up on the request, or reset the device
            print(f"raw_device: {e}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1], *map(bytes.fromhex, sys.argv[2:]))
