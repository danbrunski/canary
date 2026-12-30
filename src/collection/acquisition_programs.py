"""Which of the Rust acquisition programs (``rust/canary_acq``) a config uses.

``scripts/update_canary.sh`` asks, on the Pi, to build and run those and stop
the others: a Pi whose config uses none needs no Rust toolchain::

    python -m src.collection.acquisition_programs /etc/canary/canary.yaml

prints one program per line, each also the name of its systemd service.
"""

from __future__ import annotations

import sys
from pathlib import Path

from src.config import CanaryConfig

#: Every program the crate builds, whether this config uses it or not.
PROGRAMS = ("canary-can-rx", "canary-adc")


def programs_for(config: CanaryConfig) -> tuple[str, ...]:
    hardware = config.hardware
    wanted = {
        "canary-can-rx": hardware.can_receiver.mode == "process",
        "canary-adc": hardware.hat_adc.reader == "process"
        and (hardware.hat_adc.enabled or hardware.supply_voltage.enabled),
    }
    return tuple(name for name in PROGRAMS if wanted[name])


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m src.collection.acquisition_programs <canary.yaml>", file=sys.stderr)
        return 2
    for name in programs_for(CanaryConfig.from_yaml(Path(argv[0]))):
        print(name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
