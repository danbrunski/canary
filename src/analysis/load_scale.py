"""Re-space a tune for a new load scale, and say what that cannot keep (W12.F5).

The ECM turns base fuel schedule into a load point by dividing by one calibration word, the
load scale. Every table on a load axis ends at that word, so raising it makes room at the
top and moves every lookup below it. :func:`respace` makes the edits that put the tables
back where they were; :func:`check` reads the image before and the image after with the
ECM's own arithmetic (:mod:`src.decode.ecm_lookup`) and says how far apart they are.
Nothing here chooses a scale, and nothing here writes to an ECU.

What a caller can rely on:

- **The axes stay as they are** unless the caller names one to move. A cell at breakpoint
  ``b`` becomes what the old table gives at the same air, ``b x new / old``, rounded to the
  nearest count.
- **The last column stays the last column.** The full-pedal switch selects it whatever the
  load, so it is never interpolated.
- **Nothing is invented above the old scale.** Those columns hold the old last column and
  are listed (:attr:`TableResult.carried`).
- **What cannot be kept is reported, not hidden.** Breakpoints that no longer line up leave
  an error between them; :attr:`TableCheck.worst` is the largest one over every load the ECM
  can see. :attr:`TableResult.moved_axis_error` says what moving the breakpoints instead would
  leave, for the reader who has to choose.
- **It refuses rather than guesses** (:class:`LoadScaleRefusalError`): an image whose scale is
  not the declared one, a table on a declared load axis that the declaration does not name, a
  scale below the old one, an axis that does not rise.

Which tables read the load, and how, is vehicle data: ``load_scale.yaml``.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from src.analysis.rom_effects import CellEdit, make_candidate
from src.analysis.rom_map import DTYPE_BYTES, RomMap, Table
from src.decode.ecm_lookup import FRACTION_ONE, WORD_MAX, interpolate_q16, search_axis
from src.refusal import ReasonedRefusal
from src.strict_model import FrozenStrictModel
from src.yaml_load import load_yaml_model

LOAD_SCALE_FILE = "load_scale.yaml"

Treatment = Literal["respace", "thresholds", "with_scale", "against_scale", "follows"]

#: Where a signed 32-bit dividend turns negative.
_SIGNED_LIMIT = 1 << 31
#: How finely base fuel schedule is stepped for an input too fine to visit every value of.
_COARSE_STEP = 64


class LoadScaleRefusalError(ReasonedRefusal, ValueError):
    """A re-spacing that cannot be made; ``reason`` names why."""


# -- the declaration ------------------------------------------------------------------------


class Scale(FrozenStrictModel):
    #: The one-cell table holding the scale.
    table: str
    #: The raw scale the vehicle's tables are spaced for.
    value: int = Field(gt=0, le=WORD_MAX)
    copies: list[str] = Field(default_factory=list)
    evidence: str = Field(min_length=1)


class LoadInput(FrozenStrictModel):
    """One number the program makes from base fuel schedule and the scale."""

    id: str
    numerator: int = Field(gt=0)
    limit: int = Field(gt=0, le=WORD_MAX)
    doubled: bool = False
    signed_dividend: bool = False
    evidence: str = Field(min_length=1)

    def value(self, schedule: int, scale: int) -> int:
        dividend = schedule * self.numerator
        if self.signed_dividend and dividend >= _SIGNED_LIMIT:
            return self.limit
        value = min(self.limit, dividend // scale)
        return min(self.limit, 2 * value) if self.doubled else value

    def schedule(self, value: float, scale: int) -> float:
        """The base fuel schedule at which this input reaches ``value``."""
        return value * scale / (self.numerator * (2 if self.doubled else 1))


class Breakpoints(FrozenStrictModel):
    """An axis the program holds in its code instead of in a table."""

    first: int = Field(ge=0)
    step: int = Field(gt=0)


class Reader(FrozenStrictModel):
    """One table that depends on the scale."""

    table: str
    treatment: Treatment
    input: str | None = None
    breakpoints: Breakpoints | None = None
    #: The full-pedal switch selects this table's last column whatever the load.
    full_pedal_column: bool = False
    drives: str = Field(min_length=1)

    @model_validator(mode="after")
    def _has_its_input(self) -> Reader:
        needs = self.treatment not in ("with_scale", "against_scale")
        if needs != (self.input is not None):
            raise ValueError(
                f"{self.table}: a {self.treatment} reader {'needs' if needs else 'takes no'} input"
            )
        if self.treatment != "respace" and (self.breakpoints or self.full_pedal_column):
            raise ValueError(f"{self.table}: only a re-spaced table has breakpoints or a column")
        return self


class Uncompensated(FrozenStrictModel):
    """Something the scale moves that no table can put back."""

    what: str = Field(min_length=1)
    where: str = Field(min_length=1)
    effect: str = Field(min_length=1)


class LoggedChannels(FrozenStrictModel):
    """The channel specs (:mod:`src.analysis.channels`) a drive logs the lookup's inputs on."""

    schedule: str
    rpm: str


class LoadScale(FrozenStrictModel):
    """``load_scale.yaml``."""

    schema_version: Literal[1]
    scale: Scale
    inputs: list[LoadInput] = Field(min_length=1)
    readers: list[Reader] = Field(min_length=1)
    #: Load axes only the readers above use, and why that is known: the ones that may move.
    movable_axes: dict[str, str] = Field(default_factory=dict)
    #: Tables on a load axis that the running program does not read.
    unread: list[str] = Field(default_factory=list)
    uncompensated: list[Uncompensated] = Field(default_factory=list)
    logged: LoggedChannels | None = None

    @model_validator(mode="after")
    def _names_agree(self) -> LoadScale:
        known = {i.id for i in self.inputs}
        unknown = sorted({r.input for r in self.readers if r.input is not None} - known)
        if unknown:
            raise ValueError(f"readers use undeclared inputs {unknown}")
        named = [r.table for r in self.readers] + self.unread + [self.scale.table]
        repeated = sorted({t for t in named if named.count(t) > 1})
        if repeated:
            raise ValueError(f"tables {repeated} are named twice")
        return self

    def input_of(self, reader: Reader) -> LoadInput:
        return next(i for i in self.inputs if i.id == reader.input)


def load_load_scale(path: Path) -> LoadScale:
    return load_yaml_model(path, LoadScale).model


# -- reading a table as the ECM does ----------------------------------------------------------


@dataclass(frozen=True)
class _Grid:
    """One table of one image: cells split into value and flag bits, and its load axis."""

    table: Table
    slot: int | None
    rows: list[list[int]]
    flags: list[list[int]]
    axis: list[int]

    def at(self, row: int, value: int) -> tuple[int, int]:
        """What the ECM reads on one row: the value, and the flag bits of the cell at or below."""
        hit = search_axis(self.axis, value)
        assert hit is not None
        cells, fraction = self.rows[row], hit.fraction_q16
        found = cells[hit.index]
        if fraction:
            found = interpolate_q16(found, cells[hit.index + 1], fraction)
        return found, self.flags[row][hit.index]

    def exactly(self, row: int, value: Fraction) -> tuple[Fraction, int]:
        """The same lookup between whole counts, without the ECM's truncation."""
        index = max(0, bisect_right(self.axis, value) - 1)
        cells = self.rows[row]
        if index == len(cells) - 1 or value <= self.axis[index]:
            return Fraction(cells[index]), self.flags[row][index]
        part = (value - self.axis[index]) / (self.axis[index + 1] - self.axis[index])
        return cells[index] + (cells[index + 1] - cells[index]) * part, self.flags[row][index]


def _slot_of(table: Table, slot: int | None) -> int | None:
    return None if table.slot_offset is None else slot


def _read(image: bytes, rom_map: RomMap, table: Table, slot: int | None) -> list[list[int]]:
    width = DTYPE_BYTES[table.dtype]
    start = rom_map.table_address(table, _slot_of(table, slot))
    flat = [
        int.from_bytes(image[at : at + width], "big")
        for at in range(start, start + table.size, width)
    ]
    return [flat[r * table.cols : (r + 1) * table.cols] for r in range(table.rows)]


def _grid(image: bytes, rom_map: RomMap, reader: Reader, slot: int | None) -> _Grid:
    table = rom_map.table(reader.table)
    if reader.breakpoints is not None:
        first, step = reader.breakpoints.first, reader.breakpoints.step
        axis = [first + step * i for i in range(table.cols)]
    elif table.axes.cols is not None:
        axis = _read(image, rom_map, rom_map.table(table.axes.cols), slot)[0]
    else:
        raise LoadScaleRefusalError(
            "axis_unknown", f"{table.id} has no load axis in the ROM map and none is declared"
        )
    if len(axis) != table.cols or any(b <= a for a, b in zip(axis, axis[1:], strict=False)):
        raise LoadScaleRefusalError(
            "axis_not_rising",
            f"{table.id}'s load axis {axis} is not {table.cols} rising breakpoints",
        )
    mask = None if table.decode is None else table.decode.mask
    raw = _read(image, rom_map, table, slot)
    if mask is None:
        return _Grid(table, slot, raw, [[0] * table.cols for _ in raw], axis)
    return _Grid(
        table,
        slot,
        [[v & mask for v in r] for r in raw],
        [[v & ~mask for v in r] for r in raw],
        axis,
    )


# -- the check ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Difference:
    """One load (and row) where the image after does not read what the image before did."""

    schedule: int
    row: int
    row_label: str
    was: int
    now: int

    @property
    def error(self) -> int:
        return self.now - self.was


@dataclass(frozen=True)
class TableCheck:
    table: str
    treatment: Treatment
    #: The largest difference in raw counts; None when nothing differs.
    worst: Difference | None = None
    #: How many (row, load) pairs were compared, and how many are more than a count apart.
    compared: int = 0
    over_one_count: int = 0
    #: The widest stretch of base fuel schedule read with other flag bits, or in another band.
    schedule_off: int = 0
    #: For a value scaled with or against the scale: how far off rounding left it, %.
    rounding_pct: float = 0.0

    @property
    def worst_error(self) -> int:
        return 0 if self.worst is None else self.worst.error


def _schedules(source: LoadInput, scales: Iterable[int]) -> list[int]:
    """Every base fuel schedule at which ``source`` changes under either scale."""
    if source.numerator > WORD_MAX >> 4:
        return [*range(0, WORD_MAX + 1, _COARSE_STEP), WORD_MAX]
    out = {0, WORD_MAX}
    for scale in scales:
        for value in range(source.limit + 1):
            at = -(-value * scale // source.numerator)
            if at <= WORD_MAX:
                out.add(at)
    return sorted(out)


def _row_label(image: bytes, rom_map: RomMap, table: Table, row: int) -> str:
    if table.axes.rows is None:
        return f"row {row}"
    axis = rom_map.table(table.axes.rows)
    raw = [v for line in _read(image, rom_map, axis, None) for v in line][row]
    value = None if axis.decode is None else axis.decode.apply(raw)
    if value is None or axis.decode is None:
        return f"row {row}"
    return f"{value:g} {axis.decode.unit}"


def _compare_grids(
    before: _Grid, after: _Grid, pairs: Sequence[tuple[int, int, int]], label: Mapping[int, str]
) -> tuple[Difference | None, int, int, int]:
    """Each row, and halfway to the next, at every ``(schedule, old input, new input)``."""
    worst: Difference | None = None
    compared = over = off = 0
    ends = [schedule for schedule, _, _ in pairs[1:]] + [WORD_MAX + 1]
    count = len(before.rows)
    started: list[int | None] = [None] * count
    for (schedule, old, new), end in zip(pairs, ends, strict=True):
        olds = [before.at(row, old) for row in range(count)]
        news = [after.at(row, new) for row in range(count)]
        for row in range(count):
            if olds[row][1] != news[row][1]:
                began = started[row]
                began = started[row] = schedule if began is None else began
                off = max(off, end - began)
            else:
                started[row] = None
            readings = [(olds[row][0], news[row][0])]
            if row + 1 < count:
                half = FRACTION_ONE // 2
                readings.append(
                    (
                        interpolate_q16(olds[row][0], olds[row + 1][0], half),
                        interpolate_q16(news[row][0], news[row + 1][0], half),
                    )
                )
            for between, (was, now) in enumerate(readings):
                compared += 1
                over += abs(now - was) > 1
                if now != was and (worst is None or abs(now - was) > abs(worst.error)):
                    name = label[row] if not between else f"between {label[row]} and the next"
                    worst = Difference(schedule, row, name, was, now)
    return worst, compared, over, off


def _bands_off(
    before: Sequence[int], after: Sequence[int], pairs: Sequence[tuple[int, int, int]]
) -> int:
    """The widest stretch of schedule in another band: the first limit the input is not above."""
    ends = [schedule for schedule, _, _ in pairs[1:]] + [WORD_MAX + 1]
    widest, began = 0, None
    for (schedule, old, new), end in zip(pairs, ends, strict=True):
        if sum(old > limit for limit in before) != sum(new > limit for limit in after):
            began = schedule if began is None else began
            widest = max(widest, end - began)
        else:
            began = None
    return widest


def scale_of(image: bytes, rom_map: RomMap, spec: LoadScale) -> int:
    return _read(image, rom_map, rom_map.table(spec.scale.table), None)[0][0]


def check(
    before: bytes, after: bytes, rom_map: RomMap, spec: LoadScale, *, slot: int | None
) -> list[TableCheck]:
    """How far apart two images read, table by table, at the same air.

    It reads the scale and the cells from the images, so it does not depend on how the
    second one was made: an image with only its scale changed fails it.
    """
    old, new = scale_of(before, rom_map, spec), scale_of(after, rom_map, spec)
    return [_check_one(before, after, rom_map, spec, r, slot, old, new) for r in spec.readers]


def _check_one(  # noqa: PLR0913 - two images, their scales and what to read
    before: bytes,
    after: bytes,
    rom_map: RomMap,
    spec: LoadScale,
    reader: Reader,
    slot: int | None,
    old: int,
    new: int,
) -> TableCheck:
    table = rom_map.table(reader.table)
    if reader.treatment in ("with_scale", "against_scale"):
        ratio = new / old if reader.treatment == "with_scale" else old / new
        pairs = zip(
            *(
                [v for row in _read(image, rom_map, table, slot) for v in row]
                for image in (before, after)
            ),
            strict=True,
        )
        rounding = [100 * (now / (was * ratio) - 1) for was, now in pairs if was]
        return TableCheck(
            table.id,
            reader.treatment,
            rounding_pct=max(rounding, key=abs, default=0.0),
            compared=len(rounding),
        )
    source = spec.input_of(reader)
    inputs = [
        (at, source.value(at, old), source.value(at, new)) for at in _schedules(source, (old, new))
    ]
    if reader.treatment == "thresholds":
        was_limits, now_limits = (
            [v for row in _read(image, rom_map, table, slot) for v in row]
            for image in (before, after)
        )
        return TableCheck(
            table.id,
            reader.treatment,
            compared=len(inputs),
            schedule_off=_bands_off(was_limits, now_limits, inputs),
        )
    if reader.treatment == "follows":
        # It divides a number that moves with it, so it has to stay the curve it was.
        changed = sum(
            a != b
            for x, y in zip(
                _read(before, rom_map, table, slot), _read(after, rom_map, table, slot), strict=True
            )
            for a, b in zip(x, y, strict=True)
        )
        return TableCheck(table.id, reader.treatment, compared=table.size, over_one_count=changed)
    label = {row: _row_label(before, rom_map, table, row) for row in range(table.rows)}
    worst, compared, over, off = _compare_grids(
        _grid(before, rom_map, reader, slot), _grid(after, rom_map, reader, slot), inputs, label
    )
    return TableCheck(table.id, reader.treatment, worst, compared, over, off)


def check_points(
    before: bytes,
    after: bytes,
    rom_map: RomMap,
    spec: LoadScale,
    points: Iterable[tuple[float, int]],
    *,
    slot: int | None,
) -> dict[str, TableCheck]:
    """:func:`check` at logged ``(rpm, base fuel schedule)`` points, for the re-spaced tables
    whose rows are rpm."""
    old, new = scale_of(before, rom_map, spec), scale_of(after, rom_map, spec)
    logged = list(points)
    out: dict[str, TableCheck] = {}
    for reader in spec.readers:
        table = rom_map.table(reader.table)
        if reader.treatment != "respace" or table.axes.rows is None:
            continue
        axis = rom_map.table(table.axes.rows)
        if axis.decode is None or axis.decode.unit != "rpm" or axis.decode.scale is None:
            continue
        # Quarter counts: the rpm word the wide lookups compare is four to an axis count.
        rows = [4 * v for line in _read(before, rom_map, axis, None) for v in line]
        source = spec.input_of(reader)
        grids = [_grid(image, rom_map, reader, slot) for image in (before, after)]
        worst: Difference | None = None
        over = 0
        for rpm, schedule in logged:
            hit = search_axis(rows, round(4 * rpm / axis.decode.scale))
            assert hit is not None
            read = []
            for grid, scale in zip(grids, (old, new), strict=True):
                value = source.value(schedule, scale)
                upper = grid.at(hit.index, value)[0]
                if hit.fraction_q16:
                    lower = grid.at(hit.index + 1, value)[0]
                    upper = interpolate_q16(upper, lower, hit.fraction_q16)
                read.append(upper)
            was, now = read
            over += abs(now - was) > 1
            if now != was and (worst is None or abs(now - was) > abs(worst.error)):
                worst = Difference(schedule, hit.index, f"{rpm:g} rpm", was, now)
        out[table.id] = TableCheck(table.id, reader.treatment, worst, len(logged), over)
    return out


# -- the re-spacing -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Carried:
    """A column at or above the old scale: it holds the old last column."""

    column: int
    load: int
    schedule: int


@dataclass(frozen=True)
class TableResult:
    table: str
    slot: int | None
    treatment: Treatment
    drives: str
    edits: tuple[CellEdit, ...]
    check: TableCheck
    #: Base fuel schedule at each column after the change (a re-spaced table only).
    columns: tuple[int, ...] = ()
    carried: tuple[Carried, ...] = ()
    #: Cells whose flag bits changed; an edit spec cannot say those (``masked_bits_changed``).
    flag_cells: tuple[tuple[int, int], ...] = ()
    #: For an axis that may move: where its breakpoints would go to keep the cells as they are,
    #: and the worst difference that would leave.
    moved_axis: tuple[int, ...] = ()
    moved_axis_error: int | None = None


@dataclass(frozen=True)
class Respacing:
    old_scale: int
    new_scale: int
    #: The edits to the scale itself and to its copies.
    scale_edits: tuple[CellEdit, ...]
    #: The breakpoints of the axes the caller asked to move.
    axis_edits: tuple[CellEdit, ...]
    tables: tuple[TableResult, ...]
    uncompensated: tuple[Uncompensated, ...]
    #: The base image with every edit applied, checksums stale. The image itself when none.
    image: bytes = field(repr=False)

    @property
    def edits(self) -> list[CellEdit]:
        return [*self.scale_edits, *self.axis_edits, *(e for t in self.tables for e in t.edits)]


def _undeclared(rom_map: RomMap, spec: LoadScale) -> list[str]:
    """Mapped tables that share a declared reader's load axis and that nobody declared."""
    mapped = {t.id: t for t in rom_map.tables}
    readers = {r.table for r in spec.readers}
    axes = {mapped[r].axes.cols for r in readers if r in mapped} - {None}
    declared = readers | set(spec.unread)
    return sorted(t.id for t in rom_map.tables if t.axes.cols in axes and t.id not in declared)


def _check_request(image: bytes, rom_map: RomMap, spec: LoadScale, new_scale: int) -> int:
    mapped = {t.id for t in rom_map.tables}
    missing = sorted({spec.scale.table, *(r.table for r in spec.readers)} - mapped)
    if missing:
        raise LoadScaleRefusalError(
            "table_unknown", f"{missing} are declared but the ROM map has no such tables"
        )
    if undeclared := _undeclared(rom_map, spec):
        raise LoadScaleRefusalError(
            "table_not_declared",
            f"{undeclared} are on a load axis that moves with the scale, and {LOAD_SCALE_FILE} "
            "does not say what to do with them",
        )
    old = scale_of(image, rom_map, spec)
    if old != spec.scale.value:
        raise LoadScaleRefusalError(
            "scale_mismatch",
            f"this image's scale is {old:,}; its tables are declared to be spaced for "
            f"{spec.scale.value:,}, so what they were spaced for is not known",
        )
    if not old <= new_scale <= WORD_MAX:
        raise LoadScaleRefusalError(
            "scale_out_of_range",
            f"{new_scale:,} is not between today's {old:,} and {WORD_MAX:,}: a lower scale would "
            "cut off loads the tables cover now, and the word holds no more",
        )
    return old


def _respaced(grid: _Grid, ratio: Fraction) -> tuple[list[list[int]], list[int], list[int]]:
    """New raw cells, the carried-on columns, and the breakpoints that would keep the cells."""
    last = len(grid.axis) - 1
    raw = []
    for row in range(len(grid.rows)):
        line = []
        for column, point in enumerate(grid.axis):
            if column == last:
                line.append(grid.rows[row][last] | grid.flags[row][last])
                continue
            value, flag = grid.exactly(row, point * ratio)
            line.append(int(value + Fraction(1, 2)) | flag)
        raw.append(line)
    carried = [c for c, point in enumerate(grid.axis) if point * ratio >= grid.axis[last]]
    return raw, carried, _moved(grid.axis, ratio)


def _moved(axis: Sequence[int], ratio: Fraction) -> list[int]:
    """The breakpoints at the same air under the new scale. Two that would round to one count
    are kept a count apart, so a step between them stays a step."""
    out: list[int] = []
    for point in axis:
        at = int(point / ratio + Fraction(1, 2))
        out.append(max(at, out[-1] + 1) if out else at)
    return out


def _threshold(limit: int, ratio: Fraction) -> int:
    """The last whole input still inside the band that ended at ``limit``."""
    return int((limit + 1) / ratio + Fraction(1, 2)) - 1


def _edits(
    table: Table, slot: int | None, old: Sequence[Sequence[int]], new: Sequence[Sequence[int]]
) -> tuple[CellEdit, ...]:
    return tuple(
        CellEdit(table.id, r, c, raw, slot=slot)
        for r, line in enumerate(new)
        for c, raw in enumerate(line)
        if raw != old[r][c]
    )


def _moved_axis_error(
    grid: _Grid, axis: Sequence[int], source: LoadInput, old: int, new: int
) -> int:
    """The worst difference if the breakpoints moved and the cells stayed."""
    moved = _Grid(grid.table, grid.slot, grid.rows, grid.flags, list(axis))
    pairs = [
        (at, source.value(at, old), source.value(at, new)) for at in _schedules(source, (old, new))
    ]
    label = {row: "" for row in range(len(grid.rows))}
    worst = _compare_grids(grid, moved, pairs, label)[0]
    return 0 if worst is None else worst.error


def _axis_edits(
    image: bytes, rom_map: RomMap, spec: LoadScale, axes: Collection[str], ratio: Fraction
) -> tuple[CellEdit, ...]:
    if unknown := sorted(set(axes) - spec.movable_axes.keys()):
        raise LoadScaleRefusalError(
            "axis_not_movable",
            f"{unknown} may be read by more than the declared load tables; "
            f"{LOAD_SCALE_FILE} names {sorted(spec.movable_axes)}",
        )
    out: list[CellEdit] = []
    for name in sorted(axes):
        table = rom_map.table(name)
        cells = _read(image, rom_map, table, None)
        out.extend(_edits(table, None, cells, [_moved(cells[0], ratio)]))
    return tuple(out)


def respace(  # noqa: PLR0913 - an image, what describes it, the scale and where to put it
    image: bytes,
    rom_map: RomMap,
    spec: LoadScale,
    new_scale: int,
    *,
    slot: int | None,
    move_axes: Collection[str] = (),
) -> Respacing:
    """The edits that keep ``image``'s tune where it is, in air, at ``new_scale``.

    ``slot`` is the map slot the ECM runs, None on a program without slots. ``move_axes``
    names load axes whose breakpoints move instead of their tables' cells: closer below the old
    scale, and the last column still starts there, so it makes no room above. Refuses by name:
    ``table_unknown``, ``table_not_declared``, ``scale_mismatch``, ``scale_out_of_range``,
    ``axis_unknown``, ``axis_not_rising``, ``axis_not_movable``, ``value_out_of_range``.
    """
    old = _check_request(image, rom_map, spec, new_scale)
    ratio = Fraction(new_scale, old)
    axis_edits = _axis_edits(image, rom_map, spec, move_axes, ratio)
    drafts: list[TableResult] = []
    for reader in spec.readers:
        table = rom_map.table(reader.table)
        where = _slot_of(table, slot)
        cells = _read(image, rom_map, table, slot)
        blank = TableCheck(table.id, reader.treatment)
        extra: dict[str, Any] = {}
        new: list[list[int]] = [list(line) for line in cells]
        if reader.treatment == "respace":
            source = spec.input_of(reader)
            grid = _grid(image, rom_map, reader, slot)
            respaced, carried, moved = _respaced(grid, ratio)
            stays = table.axes.cols in move_axes
            new = new if stays else respaced
            axis = moved if stays else grid.axis
            columns = tuple(round(source.schedule(p, new_scale)) for p in axis)
            extra = {
                "columns": columns,
                "carried": tuple(Carried(c, grid.axis[c], columns[c]) for c in carried)
                if ratio != 1 and not stays
                else (),
                "flag_cells": _flag_cells(table, cells, new),
            }
            if table.axes.cols in spec.movable_axes:
                extra["moved_axis"] = tuple(moved)
                extra["moved_axis_error"] = _moved_axis_error(grid, moved, source, old, new_scale)
        elif reader.treatment == "thresholds":
            new = [[_threshold(v, ratio) for v in line] for line in cells]
        elif reader.treatment in ("with_scale", "against_scale"):
            factor = ratio if reader.treatment == "with_scale" else 1 / ratio
            new = [[int(v * factor + Fraction(1, 2)) for v in line] for line in cells]
        edits = _edits(table, where, cells, new)
        drafts.append(
            TableResult(table.id, where, reader.treatment, reader.drives, edits, blank, **extra)
        )
    scale_edits = _scale_edits(image, rom_map, spec, new_scale)
    every = [*scale_edits, *axis_edits, *(e for d in drafts for e in d.edits)]
    after = (
        make_candidate(image, rom_map, every, base_label=f"load scale {new_scale}").image
        if every
        else image
    )
    checks = {c.table: c for c in check(image, after, rom_map, spec, slot=slot)}
    return Respacing(
        old_scale=old,
        new_scale=new_scale,
        scale_edits=scale_edits,
        axis_edits=axis_edits,
        tables=tuple(replace(d, check=checks[d.table]) for d in drafts),
        uncompensated=tuple(spec.uncompensated),
        image=after,
    )


def _flag_cells(
    table: Table, old: Sequence[Sequence[int]], new: Sequence[Sequence[int]]
) -> tuple[tuple[int, int], ...]:
    mask = None if table.decode is None else table.decode.mask
    if mask is None:
        return ()
    return tuple(
        (r, c)
        for r, line in enumerate(new)
        for c, raw in enumerate(line)
        if (raw ^ old[r][c]) & ~mask
    )


def _scale_edits(
    image: bytes, rom_map: RomMap, spec: LoadScale, new_scale: int
) -> tuple[CellEdit, ...]:
    mapped = {t.id: t for t in rom_map.tables}
    out = []
    for name in (spec.scale.table, *spec.scale.copies):
        table = mapped.get(name)
        if table is None:  # CANary's own ROM has no slots, so no copies
            continue
        for slot in rom_map.table_slots(table):
            if _read(image, rom_map, table, slot)[0][0] != new_scale:
                out.append(CellEdit(table.id, 0, 0, new_scale, slot=slot))
    return tuple(out)


def spec_edits(result: Respacing, rom_map: RomMap, image: bytes) -> list[dict[str, Any]]:
    """The edits in the ROM Editor's edit-spec form (:mod:`src.analysis.rom_edit_spec`).

    A spec never changes a cell's flag bits (``masked_bits_changed``), so a cell in
    :attr:`TableResult.flag_cells` keeps the flag it has and moves its value only; the caller
    has to say so. The whole change, flags included, is :attr:`Respacing.edits`.
    """
    groups: dict[tuple[str, int | None, int], list[list[int]]] = {}
    for edit in result.edits:
        table = rom_map.table(edit.table)
        mask = None if table.decode is None else table.decode.mask
        raw, was = edit.raw, _read(image, rom_map, table, edit.slot)[edit.row][edit.col]
        if mask is not None:
            raw = (raw & mask) | (was & ~mask)
        if raw != was:
            groups.setdefault((edit.table, edit.slot, raw), []).append([edit.row, edit.col])
    return [
        {"table": table, **({} if slot is None else {"slot": slot}), "cells": cells, "set_raw": raw}
        for (table, slot, raw), cells in groups.items()
    ]


__all__ = [
    "LOAD_SCALE_FILE",
    "Breakpoints",
    "Carried",
    "Difference",
    "LoadInput",
    "LoadScale",
    "LoadScaleRefusalError",
    "LoggedChannels",
    "Reader",
    "Respacing",
    "Scale",
    "TableCheck",
    "TableResult",
    "Uncompensated",
    "check",
    "check_points",
    "load_load_scale",
    "respace",
    "scale_of",
    "spec_edits",
]
