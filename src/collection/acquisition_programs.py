"""Which of the Rust acquisition programs (``rust/canary_acq``) a config uses.

``scripts/lib/acquisition.sh`` asks, on the Pi, to build and run those and
remove the others::

    python -m src.collection.acquisition_programs /etc/canary/canary.yaml

prints one program per line, each also the name of its systemd service. With
``--required`` it leaves out what the config only uses if it is there: a Pi
where that cannot be built goes without.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from src.config import CanaryConfig, HardwareConfig

#: Every program the crate builds, whether this config uses it or not.
PROGRAMS = ("canary-can-rx", "canary-adc")
#: Where they are installed. A program is there only while its service is
#: enabled: ``acquisition.sh`` removes it with the service.
INSTALLED = Path("/usr/local/lib/canary")
#: The interface ``canary-can-rx.service`` receives.
_SERVICE_BUS = ("socketcan", "can0")


def wants_can_receiver(hardware: HardwareConfig) -> bool:
    """Whether ``canary-can-rx`` should receive this config's bus, if it can."""
    if hardware.can_receiver.mode == "auto":
        return (hardware.can.interface, hardware.can.channel) == _SERVICE_BUS
    return hardware.can_receiver.mode == "process"


def uses_can_receiver(hardware: HardwareConfig) -> bool:
    """Whether the daemon takes its broadcast frames from ``canary-can-rx``."""
    if hardware.can_receiver.mode == "process":
        return True
    return wants_can_receiver(hardware) and os.access(INSTALLED / "canary-can-rx", os.X_OK)


def programs_for(config: CanaryConfig, *, required: bool = False) -> tuple[str, ...]:
    hardware = config.hardware
    wanted = {
        "canary-can-rx": hardware.can_receiver.mode == "process"
        or (not required and wants_can_receiver(hardware)),
        "canary-adc": hardware.hat_adc.reader == "process"
        and (hardware.hat_adc.enabled or hardware.supply_voltage.enabled),
    }
    return tuple(name for name in PROGRAMS if wanted[name])


def main(argv: list[str]) -> int:
    required = "--required" in argv
    paths = [argument for argument in argv if argument != "--required"]
    if len(paths) != 1:
        print(
            "usage: python -m src.collection.acquisition_programs [--required] <canary.yaml>",
            file=sys.stderr,
        )
        return 2
    for name in programs_for(CanaryConfig.from_yaml(Path(paths[0])), required=required):
        print(name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
