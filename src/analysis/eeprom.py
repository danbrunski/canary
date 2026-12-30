"""What a copy of the ECM's EEPROM says (W14).

The chip is a row of 16-bit words, called records. Which record holds what, and how sure
that is, is vehicle data: ``rom_eeprom.yaml``, the profile's own or its platform's. This
module reads that file and applies it to a copy's bytes. It never touches the bus; the
read is :mod:`src.control.eeprom_read`.

A copy holds the VIN and probably immobilizer data. Records marked ``private`` are named
here and never shown: their values are left out of everything this module returns.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from src.collection.obd_registry import decode_vin
from src.strict_model import StrictModel
from src.vehicle.vin import VIN_LENGTH, normalize_vin
from src.yaml_load import load_yaml

#: File name of the recipe in a vehicle profile or platform directory.
EEPROM_FILE = "rom_eeprom.yaml"
#: Bytes one block request answers.
BLOCK_BYTES = 32
#: An erased word.
BLANK = 0xFFFF

Confidence = Literal["confirmed", "inferred"]
CheckStatus = Literal["pass", "fail", "not_asked"]

#: Mode 09 PID 08's counters in the order SAE J1979 lists them.
IN_USE_COUNTERS = (
    "OBDCOND",
    "IGNCNTR",
    "CATCOMP1",
    "CATCOND1",
    "CATCOMP2",
    "CATCOND2",
    "O2SCOMP1",
    "O2SCOND1",
    "O2SCOMP2",
    "O2SCOND2",
    "EGRCOMP",
    "EGRCOND",
    "AIRCOMP",
    "AIRCOND",
    "EVAPCOMP",
    "EVAPCOND",
)


# -- the recipe --------------------------------------------------------------


class EepromSession(StrictModel):
    """DiagnosticSessionControl sub-functions, in order."""

    enter: list[int] = Field(min_length=1)
    #: Sent on every way out, so CANary's normal polling is answered again.
    exit: list[int] = Field(min_length=1)

    @model_validator(mode="after")
    def _bytes(self) -> EepromSession:
        for value in (*self.enter, *self.exit):
            if not 0 <= value <= 0xFF:
                raise ValueError(f"session sub-function 0x{value:X} is not a byte")
        return self


class EepromReadSpec(StrictModel):
    #: Fixed: the service's other requests write the chip.
    service: Literal[0xA0]
    block_request: Literal[0x93]
    size: int = Field(ge=BLOCK_BYTES, le=0x10000, multiple_of=BLOCK_BYTES)


class EepromPacing(StrictModel):
    request_timeout_seconds: float = Field(gt=0, le=10)
    retry_delay_seconds: float = Field(ge=0, le=1)
    tries: int = Field(ge=1, le=50)


class EepromField(StrictModel):
    """One quantity in the bits of a word, or of each sample."""

    name: str = Field(min_length=1)
    mask: int = Field(ge=1, le=0xFFFF)
    scale: float = 1.0
    unit: str | None = None

    def value(self, raw: int) -> float | int:
        shift = (self.mask & -self.mask).bit_length() - 1
        return _scaled((raw & self.mask) >> shift, self.scale)


class EepromEntry(StrictModel):
    """What one record, or a run of them, holds."""

    first: int = Field(ge=0)
    last: int | None = None
    #: ``word``: each record on its own. ``long``: two records, one number. ``samples``: one
    #: byte per sample. ``text``: characters.
    kind: Literal["word", "long", "samples", "text"] = "word"
    group: Literal["learned", "distance", "counters", "fault_recording", "identity", "immobilizer"]
    name: str = Field(min_length=1)
    scale: float = 1.0
    unit: str | None = None
    fields: list[EepromField] = Field(default_factory=list)
    confidence: Confidence
    evidence: str = Field(min_length=1)
    #: Named, but its value is never shown.
    private: bool = False

    @property
    def records(self) -> range:
        return range(self.first, (self.first if self.last is None else self.last) + 1)

    @model_validator(mode="after")
    def _shape(self) -> EepromEntry:
        if not self.records:
            raise ValueError(f"record 0x{self.first:02X}: last comes before first")
        if self.kind == "long" and len(self.records) != 2:
            raise ValueError(f"record 0x{self.first:02X}: a long value is two records")
        if self.kind == "text" and not self.private:
            raise ValueError(f"record 0x{self.first:02X}: text identifies someone; mark it private")
        return self


class InvertedCopy(StrictModel):
    """``count`` records from ``first``, stored again from ``copy`` with every bit flipped."""

    first: int = Field(ge=0)
    copy_at: int = Field(ge=0, alias="copy")
    count: int = Field(ge=1)

    def pairs(self) -> list[tuple[int, int]]:
        return [(self.first + k, self.copy_at + k) for k in range(self.count)]


class KnownAnswers(StrictModel):
    """Records (first, last) the ECM also answers in Mode 09."""

    vin: tuple[int, int] | None = None
    monitor_counters: tuple[int, int] | None = None


class EepromProvenance(StrictModel):
    capture: str = Field(min_length=1)
    evidence: str = Field(min_length=1)


class EepromRecipe(StrictModel):
    schema_version: Literal[1]
    request_id: int = Field(ge=0, le=0x7FF)
    response_id: int = Field(ge=0, le=0x7FF)
    session: EepromSession
    read: EepromReadSpec
    pacing: EepromPacing
    records: list[EepromEntry]
    inverted_copies: list[InvertedCopy] = Field(default_factory=list)
    known_answers: KnownAnswers = Field(default_factory=KnownAnswers)
    provenance: EepromProvenance

    @model_validator(mode="after")
    def _one_meaning_each(self) -> EepromRecipe:
        listed = Counter(r for entry in self.records for r in entry.records)
        listed.update(b for copy in self.inverted_copies for _, b in copy.pairs())
        twice = sorted(r for r, n in listed.items() if n > 1)
        if twice:
            raise ValueError(f"listed twice: {', '.join(_hex(r) for r in twice)}")
        if listed and max(listed) >= self.read.size // 2:
            raise ValueError(f"record {_hex(max(listed))} is past the end of the chip")
        private = {r for entry in self.records if entry.private for r in entry.records}
        vin = self.known_answers.vin
        if vin is not None and not set(range(vin[0], vin[1] + 1)) <= private:
            raise ValueError("the VIN's records must be marked private")
        exposed = [b for c in self.inverted_copies for a, b in c.pairs() if a in private]
        if exposed:
            raise ValueError(f"{_hex(exposed[0])} would show a private record's value")
        return self


def load_eeprom_recipe(path: Path) -> EepromRecipe:
    return EepromRecipe.model_validate(load_yaml(path.read_text()))


# -- a copy's records ---------------------------------------------------------


@dataclass(frozen=True)
class _Row:
    """One line of the decoded copy: what it is, without its value."""

    records: range
    entry: EepromEntry | None
    #: The record this one is the inverted copy of.
    inverts: int | None = None

    def describe(self) -> dict[str, Any]:
        described: dict[str, Any] = {
            "records": _span(self.records),
            "first": self.records[0],
            "count": len(self.records),
            "group": "unknown",
            "name": None,
            "confidence": None,
            "evidence": None,
            "unit": None,
            "private": False,
        }
        if self.entry is None:
            return described
        name, unit = self.entry.name, self.entry.unit
        if self.inverts is not None:
            name, unit = f"{name} ({_hex(self.inverts)}), stored again with every bit flipped", None
        return described | {
            "group": self.entry.group,
            "name": name,
            "confidence": self.entry.confidence,
            "evidence": self.entry.evidence,
            "unit": unit,
            "private": self.entry.private,
        }

    def values(self, words: Sequence[int]) -> dict[str, Any]:
        """``raw``: the words. ``value``: the number they make, where they make one.
        ``fields``: each quantity's values, one per sample, newest first."""
        raw = [words[r] for r in self.records]
        entry = self.entry
        if entry is None or self.inverts is not None:
            return {"raw": raw, "value": raw[0], "fields": []}
        if entry.private:
            return {"raw": None, "value": None, "fields": []}
        parts = raw
        value: float | int | None = None
        if entry.kind == "samples":
            parts = [part for word in raw for part in divmod(word, 256)]
        elif entry.kind == "long":
            value = _scaled(raw[0] << 16 | raw[1], entry.scale)
        else:
            value = _scaled(raw[0], entry.scale)
        fields = [
            {"name": f.name, "unit": f.unit, "values": [f.value(part) for part in parts]}
            for f in entry.fields
        ]
        return {"raw": raw, "value": value, "fields": fields}


def _rows(recipe: EepromRecipe) -> Iterator[_Row]:
    """Every record of the chip once: the listed ones in the file's order, then the rest."""
    owner: dict[int, EepromEntry] = {}
    seen: set[int] = set()
    for entry in recipe.records:
        owner |= dict.fromkeys(entry.records, entry)
        seen.update(entry.records)
        runs = [range(r, r + 1) for r in entry.records] if entry.kind == "word" else [entry.records]
        for run in runs:
            yield _Row(run, entry)
    for copy in recipe.inverted_copies:
        for original, second in copy.pairs():
            seen.add(second)
            yield _Row(range(second, second + 1), owner.get(original), inverts=original)
    for record in range(recipe.read.size // 2):
        if record not in seen:
            yield _Row(range(record, record + 1), None)


def decode(data: bytes, recipe: EepromRecipe) -> dict[str, Any]:
    """The copy in words. ``records`` are the ones the recipe lists, ``unknown`` the others
    that hold something, and ``blank`` the runs of others that are erased."""
    words = _words(data, recipe)
    known: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    blank: list[int] = []
    for row in _rows(recipe):
        if row.entry is not None:
            known.append({**row.describe(), **row.values(words)})
        elif words[row.records[0]] == BLANK:
            blank.append(row.records[0])
        else:
            unknown.append({**row.describe(), **row.values(words)})
    return {"records": known, "unknown": unknown, "blank": [_span(run) for run in _runs(blank)]}


def compare(a: bytes, b: bytes, recipe: EepromRecipe) -> dict[str, Any]:
    """Only the records that differ, each with both values. A private one is named only."""
    before, after = _words(a, recipe), _words(b, recipe)
    changed = [
        {**row.describe(), "a": row.values(before), "b": row.values(after)}
        for row in _rows(recipe)
        if any(before[r] != after[r] for r in row.records)
    ]
    return {"changed": changed, "changed_count": len(changed), "same": not changed}


# -- known answers ------------------------------------------------------------


def _check(name: str, status: CheckStatus, detail: str, **more: Any) -> dict[str, Any]:
    return {"id": name, "status": status, "detail": detail, **more}


def check_stored_twice(data: bytes, recipe: EepromRecipe) -> dict[str, Any]:
    """The records the ECM stores twice must agree (C2)."""
    words = _words(data, recipe)
    pairs = [pair for copy in recipe.inverted_copies for pair in copy.pairs()]
    if not pairs:
        return _check("stored_twice", "not_asked", "the recipe names no record stored twice")
    bad = [f"{_hex(a)} and {_hex(b)}" for a, b in pairs if words[a] ^ words[b] != 0xFFFF]
    if bad:
        return _check("stored_twice", "fail", f"these do not agree: {', '.join(bad)}")
    return _check("stored_twice", "pass", f"all {len(pairs)} records stored twice agree")


def check_vin(
    data: bytes, recipe: EepromRecipe, answer: bytes | None, why_not: str
) -> dict[str, Any]:
    """The chip's VIN against Mode 09 PID 02. The VIN itself is in neither answer."""
    if recipe.known_answers.vin is None:
        return _check("vin", "not_asked", "the recipe does not say where the VIN is")
    decoded = decode_vin(answer) if answer else None
    if decoded is None:
        return _check("vin", "not_asked", why_not or "the ECM's answer holds no VIN")
    stored = stored_vin(data, recipe)
    if stored is None:
        return _check("vin", "fail", "the ECM answers a VIN and the EEPROM's records hold none")
    if stored != normalize_vin(decoded[0]):
        return _check("vin", "fail", "the EEPROM's VIN is not the one the ECM answers")
    return _check("vin", "pass", "the EEPROM's VIN is the one the ECM answers")


def stored_vin(data: bytes, recipe: EepromRecipe) -> str | None:
    """The VIN in the copy, for comparing. Never put it in a response, a log or an event."""
    if recipe.known_answers.vin is None:
        return None
    first, _last = recipe.known_answers.vin
    text = data[2 * first : 2 * first + VIN_LENGTH]
    if not text.isalnum():  # bytes: ASCII only
        return None
    return normalize_vin(text.decode("ascii"))


def check_monitor_counters(
    data: bytes, recipe: EepromRecipe, answer: bytes | None, why_not: str
) -> dict[str, Any]:
    """Every counter Mode 09 PID 08 answers must be among the chip's (C1).

    Which record holds which counter is not known, so the values are looked for. ``found``
    lists the records with each counter's value: one record is that counter. Zeros are left
    out, since they are found anywhere.
    """
    where = recipe.known_answers.monitor_counters
    if where is None:
        return _check("monitor_counters", "not_asked", "the recipe does not say where they are")
    if answer is None:
        return _check("monitor_counters", "not_asked", why_not)
    count = answer[0] if answer else 0
    if not count or len(answer) < 1 + 2 * count:
        detail = f"the ECM's answer of {len(answer)} bytes is not a list of counters"
        return _check("monitor_counters", "not_asked", detail)
    names = [*IN_USE_COUNTERS, *(f"counter {k + 1}" for k in range(len(IN_USE_COUNTERS), count))]
    asked = {
        names[k]: value
        for k in range(count)
        if (value := int.from_bytes(answer[1 + 2 * k : 3 + 2 * k], "big"))
    }
    if not asked:
        detail = "every counter the ECM answers is 0, which proves nothing"
        return _check("monitor_counters", "not_asked", detail)
    words = _words(data, recipe)
    records = range(where[0], where[1] + 1)
    found = {name: [_hex(r) for r in records if words[r] == v] for name, v in asked.items()}
    missing = Counter(asked.values()) - Counter(words[r] for r in records)
    if missing:
        names_missing = ", ".join(name for name, value in asked.items() if value in missing)
        detail = f"not in records {_span(records)}: {names_missing}"
        return _check("monitor_counters", "fail", detail, found=found)
    detail = f"all {len(asked)} counters the ECM answers above 0 are in records {_span(records)}"
    return _check("monitor_counters", "pass", detail, found=found)


# -- small things -------------------------------------------------------------


def _words(data: bytes, recipe: EepromRecipe) -> list[int]:
    if len(data) != recipe.read.size:
        raise ValueError(f"the copy is {len(data):,} bytes; the chip is {recipe.read.size:,}")
    return [int.from_bytes(data[at : at + 2], "big") for at in range(0, len(data), 2)]


def _scaled(raw: int, scale: float) -> float | int:
    return raw if scale == 1 else round(raw * scale, 4)


def _hex(record: int) -> str:
    return f"0x{record:02X}"


def _span(records: range) -> str:
    return _hex(records[0]) if len(records) == 1 else f"{_hex(records[0])}-{_hex(records[-1])}"


def _runs(records: list[int]) -> list[range]:
    runs: list[range] = []
    for record in records:
        if runs and runs[-1].stop == record:
            runs[-1] = range(runs[-1].start, record + 1)
        else:
            runs.append(range(record, record + 1))
    return runs


__all__ = [
    "BLOCK_BYTES",
    "EEPROM_FILE",
    "IN_USE_COUNTERS",
    "EepromRecipe",
    "check_monitor_counters",
    "check_stored_twice",
    "check_vin",
    "compare",
    "decode",
    "load_eeprom_recipe",
    "stored_vin",
]
