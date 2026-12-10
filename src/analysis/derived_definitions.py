"""Derived-channel input groups as an earlier revision of the source declared them (B08.1).

``src/signals/derived.py`` (and the vehicle modules beside it) declare, as literal
dict constants, which columns each derived channel reads. An artifact built last
month was built against *that month's* declarations, and importing today's module
cannot say what they were. This module reads them out of git instead:
:func:`derived_definitions_loader` takes the derived module committed before a
build time and parses it with :mod:`ast`, **never importing it** (an old revision
may not import against today's tree, and executing it is not the question).

It was the last ~230 lines of :mod:`src.analysis.artifact_lineage`, which re-exports
every name below; nothing here depends on catalog lineage, so the dependency
runs only that way (R25.9).
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from src.git_output import git_output

#: Where the derived-channel declarations have lived, newest first.
DERIVED_MODULE_PATHS: tuple[str, ...] = ("src/signals/derived.py", "src/analysis/derived.py")

#: Seconds one ``git`` read may take at an old revision.
GIT_TIMEOUT_S = 60.0

__all__ = [
    "DERIVED_MODULE_PATHS",
    "DerivedDefinitions",
    "derived_definitions_loader",
    "parse_derived_definitions",
    "parse_derived_sources",
]


@dataclass(frozen=True)
class DerivedDefinitions:
    """Derived-channel input groups as one revision of the source declared them."""

    source: str
    inputs: Mapping[str, tuple[tuple[str, ...], ...]]
    #: Columns read when present (``DERIVED_CHANNEL_OPTIONAL_INPUTS``); a
    #: channel with none declared reads none.
    optional: Mapping[str, tuple[str, ...]]


def _string_of(node: ast.AST, constants: Mapping[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def _groups_of(
    nodes: Sequence[ast.AST], constants: Mapping[str, str]
) -> tuple[tuple[str, ...], ...] | None:
    groups: list[tuple[str, ...]] = []
    for node in nodes:
        if not isinstance(node, ast.Tuple):
            return None
        members = [_string_of(element, constants) for element in node.elts]
        if not members or any(m is None for m in members):
            return None
        groups.append(tuple(m for m in members if m is not None))
    return tuple(groups) if groups else None


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _module_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for statement in tree.body:
        targets: list[ast.expr] = []
        if isinstance(statement, ast.Assign):
            targets, value = list(statement.targets), statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = value.value
    return constants


def _literal_dicts(tree: ast.Module, name: str) -> Iterator[ast.Dict]:
    """Every ``name = {...}`` / ``name: T = {...}`` dict assignment in ``tree``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AnnAssign):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if (
                isinstance(target, ast.Name)
                and target.id == name
                and isinstance(node.value, ast.Dict)
            ):
                yield node.value


def _literal_groups(
    tree: ast.Module, name: str, constants: Mapping[str, str]
) -> dict[str, tuple[tuple[str, ...], ...]]:
    """The literal ``{"derived:X": ((...), ...)}`` entries of dict ``name``."""
    declared: dict[str, tuple[tuple[str, ...], ...]] = {}
    for literal in _literal_dicts(tree, name):
        for key, value in zip(literal.keys, literal.values, strict=True):
            channel = None if key is None else _string_of(key, constants)
            if channel is None or not isinstance(value, ast.Tuple):
                continue
            groups = _groups_of(value.elts, constants)
            if groups is not None:
                declared[channel] = groups
    return declared


def _literal_columns(
    tree: ast.Module, name: str, constants: Mapping[str, str]
) -> dict[str, tuple[str, ...]]:
    """The literal ``{"derived:X": ("col", ...)}`` entries of dict ``name``."""
    declared: dict[str, tuple[str, ...]] = {}
    for literal in _literal_dicts(tree, name):
        for key, value in zip(literal.keys, literal.values, strict=True):
            channel = None if key is None else _string_of(key, constants)
            if channel is None or not isinstance(value, ast.Tuple):
                continue
            columns = [_string_of(element, constants) for element in value.elts]
            if columns and all(column is not None for column in columns):
                declared[channel] = tuple(c for c in columns if c is not None)
    return declared


def parse_derived_definitions(source: str) -> dict[str, tuple[tuple[str, ...], ...]]:
    """Literal derived-channel input declarations in one revision of the source.

    Three forms have existed, in order of authority: the
    ``DERIVED_CHANNEL_INPUTS`` dict's literal entries, ``DerivedSignal(name,
    groups, ...)`` registry entries (R05.4) and the older
    ``_append_dependency_gap(out, name, *groups)`` calls. A channel declared
    any other way (a comprehension, a vehicle module, local variables) is
    absent from the result: *not located*, which callers must not read as
    "no inputs". :func:`parse_derived_sources` adds the vehicle modules.
    """
    tree = ast.parse(source)
    constants = _module_constants(tree)
    declared = _literal_groups(tree, "DERIVED_CHANNEL_INPUTS", constants)
    registry: dict[str, tuple[tuple[str, ...], ...]] = {}
    gaps: dict[str, tuple[tuple[str, ...], ...]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = _call_name(node)
            if called == "DerivedSignal" and len(node.args) >= 2:
                name = _string_of(node.args[0], constants)
                arg = node.args[1]
                groups = _groups_of(arg.elts, constants) if isinstance(arg, ast.Tuple) else None
                if name is not None and groups is not None:
                    registry.setdefault(name, groups)
            elif called == "_append_dependency_gap" and len(node.args) >= 3:
                name = _string_of(node.args[1], constants)
                groups = _groups_of(node.args[2:], constants)
                if name is not None and groups is not None:
                    gaps.setdefault(name, groups)
    return {**gaps, **registry, **declared}


def _merge_vehicle_groups(
    declarations: Sequence[tuple[tuple[str, ...], ...]],
) -> tuple[tuple[str, ...], ...] | None:
    """``src.signals.vehicle_signals._merge``: per group, the union of every
    vehicle's alternatives in module order. ``None`` (not located) when the
    vehicles disagree on the number of groups, which that function refuses."""
    if len({len(groups) for groups in declarations}) != 1:
        return None
    return tuple(
        tuple(dict.fromkeys(column for groups in declarations for column in groups[index]))
        for index in range(len(declarations[0]))
    )


def parse_derived_sources(
    derived_source: str, vehicle_sources: Sequence[str] = ()
) -> DerivedDefinitions:
    """Every literal derived declaration in one revision: the derived module and
    its vehicle modules (``vehicle_signals/<profile>.py``, in module-name order).

    A vehicle module's ``SIGNAL_INPUTS`` and ``DERIVED_CHANNEL_INPUTS`` /
    ``DERIVED_CHANNEL_OPTIONAL_INPUTS`` are merged across vehicles the way
    ``src.signals.vehicle_signals`` merges them at import. The derived module's
    own literal forms take precedence (B08.1 made the import refuse a vehicle
    literal that disagrees with what the code builds).
    """
    tree = ast.parse(derived_source)
    constants = _module_constants(tree)
    vehicle_groups: dict[str, list[tuple[tuple[str, ...], ...]]] = {}
    vehicle_optional: dict[str, dict[str, None]] = {}
    for text in vehicle_sources:
        vehicle_tree = ast.parse(text)
        vehicle_constants = _module_constants(vehicle_tree)
        for name in ("SIGNAL_INPUTS", "DERIVED_CHANNEL_INPUTS"):
            for channel, groups in _literal_groups(vehicle_tree, name, vehicle_constants).items():
                vehicle_groups.setdefault(channel, []).append(groups)
        optional = _literal_columns(
            vehicle_tree, "DERIVED_CHANNEL_OPTIONAL_INPUTS", vehicle_constants
        )
        for channel, columns in optional.items():
            vehicle_optional.setdefault(channel, {}).update(dict.fromkeys(columns))
    merged = {
        channel: merged_groups
        for channel, declarations in vehicle_groups.items()
        if (merged_groups := _merge_vehicle_groups(declarations)) is not None
    }
    inputs = {**merged, **parse_derived_definitions(derived_source)}
    optional = {
        **{channel: tuple(columns) for channel, columns in vehicle_optional.items()},
        **_literal_columns(tree, "DERIVED_CHANNEL_OPTIONAL_INPUTS", constants),
    }
    return DerivedDefinitions("", inputs, optional)


def _vehicle_module_paths(repo: Path, rev: str, derived_path: str) -> list[str]:
    """The vehicle modules beside ``derived_path`` at ``rev``, in name order."""
    directory = f"{derived_path.rsplit('/', 1)[0]}/vehicle_signals/"
    listing = git_output(
        "ls-tree", "--name-only", rev, directory, repo=repo, check=True, timeout=GIT_TIMEOUT_S
    )
    return sorted(
        path
        for path in listing.splitlines()
        if path.endswith(".py") and not path.endswith("/__init__.py")
    )


def derived_definitions_loader(
    repo: Path,
) -> Callable[[datetime], DerivedDefinitions | None]:
    """``when -> DerivedDefinitions`` from the derived module committed before ``when``."""
    cache: dict[str, DerivedDefinitions | None] = {}

    def load(when: datetime) -> DerivedDefinitions | None:
        rev = git_output(
            "rev-list",
            "-1",
            f"--before={when.isoformat()}",
            "HEAD",
            repo=repo,
            check=True,
            timeout=GIT_TIMEOUT_S,
        ).strip()
        if not rev:
            return None
        if rev not in cache:
            found = None
            for path in DERIVED_MODULE_PATHS:
                text = git_output("show", f"{rev}:{path}", repo=repo, timeout=GIT_TIMEOUT_S)
                if text is not None:
                    vehicles = [
                        source
                        for vehicle_path in _vehicle_module_paths(repo, rev, path)
                        if (
                            source := git_output(
                                "show", f"{rev}:{vehicle_path}", repo=repo, timeout=GIT_TIMEOUT_S
                            )
                        )
                        is not None
                    ]
                    parsed = parse_derived_sources(text, vehicles)
                    found = DerivedDefinitions(f"{rev[:7]}:{path}", parsed.inputs, parsed.optional)
                    break
            cache[rev] = found
        return cache[rev]

    return load
