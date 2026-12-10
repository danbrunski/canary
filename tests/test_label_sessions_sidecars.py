"""The sidecars ``scripts/label_sessions.py`` writes, pinned byte for byte (R27.2).

The script and the daemon's classify route run one post-session pass
(``control.classification``); this pins what the script's invocation leaves on
disk for a small synthetic corpus, so moving the pass cannot change a sidecar.
The only bytes that vary between runs are the two wall-clock stamps
(``classified_at``, ``computed_at``), replaced by a placeholder before the
comparison. Regenerate the fixture with ``CANARY_REGEN_FIXTURES=1``.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

import scripts.label_sessions as label_sessions_cli
from src.storage.catalog import SessionCatalog
from tests.builders import IDLE_CHANNELS, OBD_CYCLE, ChannelTable, write_session
from tests.configs import EXAMPLE_YAML

GOLDEN = Path(__file__).parent / "fixtures" / "label_sessions_sidecars.json"
CHANNELS: ChannelTable = {**IDLE_CHANNELS, "THROTTLE_POS": (5.0, "%")}
STAMP = re.compile(r'("(?:classified_at|computed_at)": )"[^"]*"')


def _corpus(root: Path) -> list[Path]:
    return [
        write_session(root, "2026-05-20T160000", CHANNELS),
        write_session(root, "2026-05-21T160000", OBD_CYCLE, n=90, start=1_779_400_000.0),
    ]


def _sidecars(sessions: list[Path]) -> dict[str, dict[str, str]]:
    return {
        session.name: {
            path.name: STAMP.sub(r'\1"<stamp>"', path.read_text())
            for path in sorted(session.iterdir())
            if path.suffix != ".parquet"
        }
        for session in sessions
    }


def test_script_writes_the_pinned_sidecars_and_indexes_the_catalog(tmp_path: Path) -> None:
    sessions = _corpus(tmp_path)
    catalog_db = tmp_path / "catalog.db"
    rc = label_sessions_cli.main(
        [
            "--sessions-root",
            str(tmp_path),
            "--all",
            "--config",
            str(EXAMPLE_YAML),
            "--catalog-db",
            str(catalog_db),
        ]
    )
    assert rc == 0
    written = _sidecars(sessions)
    if os.environ.get("CANARY_REGEN_FIXTURES"):
        GOLDEN.write_text(json.dumps(written, indent=2, sort_keys=True) + "\n")
        pytest.skip("fixture regenerated")
    assert written == json.loads(GOLDEN.read_text())
    with SessionCatalog(catalog_db) as catalog:
        assert [row.session_id for row in catalog.list_sessions()] == [s.name for s in sessions]
