#!/usr/bin/env python3
"""Tell a CANary-PWR board that the Pi has finished shutting down.

Installed as /usr/lib/systemd/system-shutdown/canary-pwr. systemd-shutdown(8)
runs everything there last of all, with every service stopped and the file
systems unmounted or read-only, and passes "poweroff", "halt", "reboot" or
"kexec". The board cuts the Pi's 5 V after "off", and keeps it through a
reboot. A Pi 5 leaves its 3.3 V up in halt unless POWER_OFF_ON_HALT=1, so
without this the board could not tell a halted Pi from a running one.

Standalone on purpose: the checkout may be on a file system that is gone. The
numbers are the firmware's (hardware/canary-pwr-firmware/src/regs.h);
tests/test_pwr_watch.py holds the two together. It says nothing to a board it
does not recognize and never delays or fails a shutdown.
"""

import fcntl
import os
import sys

BUS = "/dev/i2c-1"
I2C_SLAVE = 0x0703
ADDR = 0x2E
MAGIC = b"CPWR"
MIN_FIRMWARE = (0, 2)
COMMAND = 0x70
GOING_DOWN = 0xD2
KEY = b"BYE"
KINDS = {"poweroff": 0, "halt": 0, "reboot": 1, "kexec": 1}


def main(argv: list[str]) -> int:
    kind = KINDS.get(argv[1] if len(argv) > 1 else "")
    if kind is None:
        return 0
    for _ in range(3):
        try:
            fd = os.open(BUS, os.O_RDWR)
        except OSError:
            return 0
        try:
            fcntl.ioctl(fd, I2C_SLAVE, ADDR)
            os.write(fd, b"\x00")
            head = os.read(fd, 6)
            if head[:4] != MAGIC or (head[4], head[5]) < MIN_FIRMWARE:
                return 0
            os.write(fd, bytes([COMMAND, GOING_DOWN, kind]) + KEY)
            return 0
        except (OSError, IndexError):
            continue
        finally:
            os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
