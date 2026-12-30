#!/usr/bin/env python3
"""Print the ``fingerprint`` line a flashed ROM needs in ``tune_revisions.yaml``.

    .venv/bin/python scripts/tune_fingerprint.py ZS44A-Tuned-20261228-2.OsirisROM

The bytes the daemon reads back from the ECU to know which tune is running: the
image at ``access.calibration_id.fingerprint`` in the DID catalog. Reads the file
only; an ``.OsirisROM`` container is decoded, anything else is taken as the plain
image.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.analysis.osiris import read_image_file
from src.decode.dids import load_did_map
from src.paths import REPO_ROOT


def fingerprint_of(image: bytes, dids_path: Path) -> str:
    access = load_did_map(dids_path).access
    declared = None if access is None or access.calibration_id is None else access.calibration_id
    if declared is None or declared.fingerprint is None:
        raise ValueError(f"{dids_path} declares no access.calibration_id.fingerprint")
    return declared.fingerprint.of(image)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("rom", type=Path, nargs="+")
    parser.add_argument("--dids", type=Path, default=REPO_ROOT / "data" / "dids.yaml")
    args = parser.parse_args(argv)
    for rom in args.rom:
        image = read_image_file(rom)
        print(f"# {rom.name}: image_sha256 {hashlib.sha256(image).hexdigest()}")
        print(f"    fingerprint: '{fingerprint_of(image, args.dids)}'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
