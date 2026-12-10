"""Re-check an artifact's lineage against the samples a session stored (B08.1).

:mod:`src.analysis.artifact_lineage` decides, from the catalog history alone, which
artifacts are affected. This is the other half: the evidence in the recordings.
Stored Mode 01 values are decoded again against the PID decoder table; stored
memory (``mem:``) channels against the entry as recorded and as it stands now; raw
``DID_<hex>`` replies against both catalog entries; and a capture manifest's
request-by-identity / name-by-catalog pairs against the current catalog.

It was the second half of ``artifact_lineage`` (R25.9). It reads that module's
catalog types and resolvers, so the dependency runs this way only: the old names
are not re-exported from ``artifact_lineage`` (a cycle), and their importers
(``tools/audit_artifact_lineage.py``, ``tests/test_artifact_lineage.py``) import
them from here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.analysis.artifact_lineage import (
    MODE01_PIDS,
    RAW_DID_RE,
    CatalogSnapshot,
    Rename,
    did_label,
    former_names,
    mode01_decoder,
    resolve_catalog_entry,
)

__all__ = [
    "MemoryRecheck",
    "Mode01Recheck",
    "find_session",
    "recheck_memory",
    "recheck_mode01",
    "redecode_raw_dids",
    "session_obd_rows",
    "stale_sidecar_labels",
]


def find_session(name: str, roots: Sequence[Path]) -> Path | None:
    for root in roots:
        for candidate in (root / name, root / "_archive" / name):
            if candidate.is_dir():
                return candidate
    return None


def session_obd_rows(session: Path, channels: Sequence[str]) -> list[tuple[Any, ...]]:
    import duckdb

    files = sorted(str(p) for p in session.glob("*.parquet"))
    if not files or not channels:
        return []
    con = duckdb.connect()
    try:
        relation = con.read_parquet(files, union_by_name=True)
        columns = set(relation.columns)
        payload = "payload" if "payload" in columns else "NULL::BLOB"
        text = "value_text" if "value_text" in columns else "NULL::VARCHAR"
        listed = ", ".join("'" + c.replace("'", "''") + "'" for c in channels)
        rows = con.execute(
            f"SELECT channel, {payload}, value_number, {text} FROM relation "  # noqa: S608
            f"WHERE source = 'obd' AND channel IN ({listed})"
        ).fetchall()
    finally:
        con.close()
    return [tuple(row) for row in rows]


@dataclass
class Mode01Recheck:
    """Stored Mode 01 values against the PID decoder applied to their payloads."""

    rows: int = 0
    with_payload: int = 0
    agree: int = 0
    disagree: int = 0
    undecodable: int = 0
    examples: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "with_payload": self.with_payload,
            "agree": self.agree,
            "disagree": self.disagree,
            "undecodable": self.undecodable,
            "examples": self.examples[:5],
        }


def recheck_mode01(rows: Iterable[tuple[Any, ...]], *, tolerance: float = 1e-6) -> Mode01Recheck:
    out = Mode01Recheck()
    for channel, payload, value, _text in rows:
        pid = MODE01_PIDS.get(str(channel))
        if pid is None:
            continue
        out.rows += 1
        if payload is None:
            continue
        out.with_payload += 1
        decoder = mode01_decoder(pid)
        decoded = None if decoder is None else decoder(bytes(payload))
        if decoded is None or value is None:
            out.undecodable += 1
            continue
        if abs(float(decoded[0]) - float(value)) <= tolerance:
            out.agree += 1
        else:
            out.disagree += 1
            out.examples.append(
                f"{channel} {bytes(payload).hex()} stored {value} decodes {decoded[0]}"
            )
    return out


def _decode_did(entry: Mapping[str, Any] | None, payload_hex: Any) -> float | None:
    if entry is None or not isinstance(payload_hex, str) or not payload_hex:
        return None
    try:
        data = bytes.fromhex(payload_hex)
    except ValueError:
        return None
    start = int(entry.get("byte_start", 0))
    length = int(entry["byte_length"])
    if len(data) < start + length:
        return None
    raw = int.from_bytes(
        data[start : start + length],
        str(entry.get("byte_order", "big")),  # type: ignore[arg-type]
        signed=bool(entry.get("signed", False)),
    )
    scale = entry.get("scale")
    if scale is None:
        return float(raw)
    return raw * float(scale) + float(entry.get("offset") or 0.0)


def _memory_value(entry: Mapping[str, Any], payload: bytes, offset: int) -> float | None:
    start = offset + int(entry.get("byte_start", 0))
    length = int(entry["byte_length"])
    if offset < 0 or len(payload) < start + length:
        return None
    raw = int.from_bytes(
        payload[start : start + length],
        str(entry.get("byte_order", "big")),  # type: ignore[arg-type]
        signed=bool(entry.get("signed", False)),
    )
    sentinel = entry.get("sentinel_raw")
    if sentinel is not None and raw == int(sentinel):
        return None
    scale = entry.get("scale")
    if scale is None:
        return float(raw)
    return raw * float(scale) + float(entry.get("offset") or 0.0)


@dataclass
class MemoryRecheck:
    """Stored RAM values against the stored window bytes, then and now.

    A stored ``mem:`` row keeps the whole window reply, and the window's start
    depended on which channels the capture selected, so a channel's offset in
    the reply is not recorded. It is recovered as the offset at which the
    catalog in force at recording reproduces the stored value (any window
    member's address is a candidate start); those bytes are then decoded with
    the current entry. A row no candidate reproduces is ``offset_unresolved``.
    """

    rows: int = 0
    with_payload: int = 0
    reproduced_at_recording: int = 0
    agree_now: int = 0
    disagree_now: int = 0
    offset_unresolved: int = 0
    examples: list[str] = field(default_factory=list)

    def add(self, other: MemoryRecheck) -> None:
        for name in (
            "rows",
            "with_payload",
            "reproduced_at_recording",
            "agree_now",
            "disagree_now",
            "offset_unresolved",
        ):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.examples.extend(other.examples)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "with_payload": self.with_payload,
            "reproduced_at_recording": self.reproduced_at_recording,
            "agree_now": self.agree_now,
            "disagree_now": self.disagree_now,
            "offset_unresolved": self.offset_unresolved,
            "examples": self.examples[:5],
        }


def recheck_memory(
    rows: Iterable[tuple[Any, ...]],
    name: str,
    recorded: CatalogSnapshot,
    current: CatalogSnapshot,
    renames: Sequence[Rename],
    *,
    tolerance: float = 1e-6,
) -> MemoryRecheck:
    """Re-decode one RAM channel's stored rows (see :class:`MemoryRecheck`)."""
    out = MemoryRecheck()
    then, _ = resolve_catalog_entry(name, "memory", recorded.memory, renames)
    now = current.memory.get(name)
    stored_names = {
        f"mem:{name}",
        *(f"mem:{old}" for old, _ in former_names(name, "memory", renames)),
    }
    if then is None or now is None:
        return out
    window = then.get("window")
    starts = sorted(
        {
            int(e["address"])
            for e in recorded.memory.values()
            if window is not None and e.get("window") == window
        }
        | {int(then["address"])}
    )
    offsets = [int(then["address"]) - start for start in starts if start <= int(then["address"])]
    for channel, payload, value, _text in rows:
        if str(channel) not in stored_names:
            continue
        out.rows += 1
        if payload is None or value is None:
            continue
        out.with_payload += 1
        data = bytes(payload)
        matches = [
            o
            for o in offsets
            if (v := _memory_value(then, data, o)) is not None
            and abs(v - float(value)) <= tolerance
        ]
        if not matches:
            out.offset_unresolved += 1
            continue
        out.reproduced_at_recording += 1
        current_values = {_memory_value(now, data, o) for o in matches}
        if (
            len(current_values) == 1
            and (cv := current_values.pop()) is not None
            and abs(cv - float(value)) <= tolerance
        ):
            out.agree_now += 1
        else:
            out.disagree_now += 1
            out.examples.append(
                f"{channel} {data.hex()} stored {value} now {sorted(map(str, current_values))}"
            )
    return out


def redecode_raw_dids(
    rows: Iterable[tuple[Any, ...]], build: CatalogSnapshot, current: CatalogSnapshot
) -> dict[str, dict[str, Any]]:
    """Each raw ``DID_<hex>`` reply decoded with the build-time and the current entry."""
    grouped: dict[str, list[str]] = {}
    for channel, _payload, _value, text in rows:
        if RAW_DID_RE.match(str(channel)):
            grouped.setdefault(str(channel), []).append(str(text) if text is not None else "")
    out: dict[str, dict[str, Any]] = {}
    for channel, payloads in sorted(grouped.items()):
        did = int(channel[4:], 16)
        then, now = build.did_by_id(did), current.did_by_id(did)
        old = [_decode_did(then, p) for p in payloads]
        new = [_decode_did(now, p) for p in payloads]
        old_ok = [v for v in old if v is not None]
        new_ok = [v for v in new if v is not None]
        out[channel] = {
            "replies": len(payloads),
            "reply_bytes": sorted({len(p) // 2 for p in payloads}),
            "build_entry": did_label(then) if then else None,
            "build_decoded": len(old_ok),
            "build_range": [min(old_ok), max(old_ok)] if old_ok else None,
            "current_entry": did_label(now) if now else None,
            "current_decoded": len(new_ok),
            "current_range": [min(new_ok), max(new_ok)] if new_ok else None,
            "identical": old == new,
        }
    return out


# --------------------------------------------------------------------------
# Session sidecars: names stored beside a request identity
# --------------------------------------------------------------------------


def stale_sidecar_labels(
    doc: Any, current: CatalogSnapshot, *, path: str = ""
) -> list[dict[str, str]]:
    """Name/identity pairs in a sidecar whose name no longer means that DID.

    A capture manifest stores each request twice: by identity
    (``identifier: 0x1102`` / ``transport_channel: DID_1102``) and by the
    name the catalog gave it then (``profile_channel`` / ``channel``). The
    identity is ground truth; a name that the current catalog gives to a
    different DID is a stale label.
    """
    found: list[dict[str, str]] = []
    if isinstance(doc, Mapping):
        did = None
        identifier = doc.get("identifier")
        transport = doc.get("transport_channel") or doc.get("channel")
        if isinstance(identifier, str) and doc.get("kind") == "did":
            did = int(identifier, 16)
        elif isinstance(transport, str) and RAW_DID_RE.match(transport):
            did = int(transport[4:], 16)
        if did is not None:
            for key in ("profile_channel", "channel"):
                name = doc.get(key)
                if not isinstance(name, str) or RAW_DID_RE.match(name):
                    continue
                entry = current.dids.get(name)
                actual = current.did_by_id(did)
                if entry is not None and int(entry["did"]) != did:
                    found.append(
                        {
                            "at": path or "/",
                            "request": f"DID 0x{did:04X}",
                            "stored_name": name,
                            "stored_name_now_reads": f"DID 0x{int(entry['did']):04X}",
                            "request_is_now": str(actual.get("name")) if actual else "uncatalogued",
                        }
                    )
        for key, value in doc.items():
            found.extend(stale_sidecar_labels(value, current, path=f"{path}/{key}"))
    elif isinstance(doc, list):
        for index, value in enumerate(doc):
            found.extend(stale_sidecar_labels(value, current, path=f"{path}/{index}"))
    return found
