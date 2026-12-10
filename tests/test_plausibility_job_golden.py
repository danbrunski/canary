"""R27.9: one drive's plausibility evaluation, pinned across its move into the library.

``scripts/evaluate_plausibility.py``'s ``run_job`` (clean scoring, plumbing
faults, realistic faults, for one drive) was library logic in a script. A move
must not change a row of its report, so this runs the script's ``main`` over
the ground-truth drive slice — clean, every plumbing kind on two observed
channels and one the drive never polled, and the realistic faults on short
windows so they grade rather than skip — and compares the whole report with
``tests/fixtures/plausibility_job_golden.json``, captured from the tree before
the move (2026-12-09). Only the wall clock (``generated_at``) and the checkout
path are left out.

Regenerate only on purpose, by a change meant to move a number::

    .venv/bin/python -m tests.test_plausibility_job_golden --write
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from src.paths import REPO_ROOT
from tests.configs import EXAMPLE_YAML

GOLDEN = Path(__file__).parent / "fixtures" / "plausibility_job_golden.json"
DRIVE_SLICE = REPO_ROOT / "tests" / "fixtures" / "ground_truth" / "drive-slice"


def _unrooted(value: Any, tmp: Path) -> Any:
    if isinstance(value, dict):
        return {k: _unrooted(v, tmp) for k, v in value.items() if k != "generated_at"}
    if isinstance(value, list):
        return [_unrooted(v, tmp) for v in value]
    if isinstance(value, str):
        return value.replace(str(tmp), "<tmp>").replace(str(REPO_ROOT), "<repo>")
    return value


def evaluation_image(tmp: Path) -> dict[str, Any]:
    from scripts.evaluate_plausibility import main

    out = tmp / "report.json"
    code = main(
        [
            "--config",
            str(EXAMPLE_YAML),
            "--profile",
            "nissan-xterra-2008",
            "--clean",
            str(DRIVE_SLICE),
            "--fault-sessions",
            str(DRIVE_SLICE),
            "--fault-channels",
            "obd:RPM",
            "obd:COOLANT_TEMP",
            "obd:NOT_A_CHANNEL",
            "--n-injections",
            "2",
            "--seed",
            "7",
            "--realistic",
            "--realistic-reps",
            "1",
            "--window-seconds",
            "20",
            "--lead-seconds",
            "10",
            "--cache-dir",
            str(tmp / "cache"),
            "--workers",
            "1",
            "--out",
            str(out),
        ]
    )
    image = _unrooted(json.loads(out.read_text()), tmp)
    assert isinstance(image, dict)
    return {"exit_code": code, "report": image}


@pytest.mark.slow  # ~10 s: the realistic sweep re-evaluates the drive per severity
def test_one_drive_s_plausibility_evaluation_matches_the_golden(tmp_path: Path) -> None:
    if not GOLDEN.exists():  # pragma: no cover - regeneration only
        raise AssertionError(f"{GOLDEN} missing; generate it with --write")
    assert evaluation_image(tmp_path) == json.loads(GOLDEN.read_text())


def _write() -> None:  # pragma: no cover - regeneration only
    with tempfile.TemporaryDirectory() as tmp:
        image = evaluation_image(Path(tmp))
    GOLDEN.write_text(json.dumps(image, indent=1, sort_keys=True) + "\n")
    print(f"wrote {GOLDEN}")


if __name__ == "__main__":  # pragma: no cover
    if "--write" in sys.argv:
        _write()
