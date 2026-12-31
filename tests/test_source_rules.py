"""Source-scan guards for rules the project has already decided (R24.8).

``tests/test_yaml_load.py`` refuses a direct ``yaml.safe_load`` anywhere. This
module is the same idea as a table: each :class:`Rule` is a pattern or AST
predicate, the files it scans, an allowlist of the files where it still occurs
today, and the incident or rule it enforces. Adding a rule is adding a row.

An allowlist is a ratchet, not a permission. Per file it records how many hits
exist today and why, and it may only shrink:

* more hits than listed (or a hit in an unlisted file) fails, naming the rule,
  the ``file:line`` and the sanctioned alternative;
* fewer hits than listed fails too ("lower the count"), and zero hits fails
  with "remove it from the allowlist", so a cleanup cannot be quietly undone
  by the next copy in the same file.

Every row also carries a ``bad`` and a ``good`` snippet. ``test_the_predicate_*``
proves the predicate flags the first and not the second, and
``test_a_violation_in_a_scanned_file_is_reported`` writes the bad snippet into
a scratch tree and checks the whole scan reports it, so a rule that has stopped
matching anything cannot pass for a clean tree.

Not folded in: ``tests/test_daemon_restart_guard.py`` (R30.1) scans shell
scripts line by line with its own comment handling and carries its own tests,
so moving it here would not be a pure move.
"""

from __future__ import annotations

import ast
import logging
import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from src.paths import REPO_ROOT

REPO = REPO_ROOT
#: Directories never walked: environments, build output, VCS and caches.
SKIPPED_DIRS = frozenset({".venv", "venv", "node_modules", "dist", ".git", "__pycache__"})

Hit = tuple[int, str]
Finder = Callable[[str, str], list[Hit]]
#: ``path -> (hits allowed today, why they are still there)``
Allowlist = Mapping[str, tuple[int, str]]


def _grant(reason: str, counts: Mapping[str, int]) -> dict[str, tuple[int, str]]:
    return {path: (count, reason) for path, count in counts.items()}


@dataclass(frozen=True)
class Rule:
    name: str
    #: The incident or rule, and the sanctioned alternative; printed on failure.
    why: str
    roots: tuple[str, ...]
    suffixes: tuple[str, ...]
    find: Finder = field(compare=False)
    allowed: Allowlist = field(compare=False)
    #: A snippet the predicate must flag, and one it must not.
    bad: str = ""
    good: str = ""
    #: Repo-relative paths the rule does not apply to (the thing's own home).
    exempt: Callable[[str], bool] = field(default=lambda rel: False, compare=False)


# --- predicates -----------------------------------------------------------


@cache
def _parse(text: str) -> ast.Module | None:
    """One parse per distinct file text, shared by every rule that reads it."""
    try:
        return ast.parse(text)
    except SyntaxError:
        return None


def _regex_finder(pattern: str, *, skip_comments: bool = False) -> Finder:
    compiled = re.compile(pattern)

    def find(rel: str, text: str) -> list[Hit]:
        hits: list[Hit] = []
        for number, line in enumerate(text.splitlines(), 1):
            if skip_comments and line.lstrip().startswith(("//", "*", "/*")):
                continue
            if compiled.search(line):
                hits.append((number, line.strip()))
        return hits

    return find


def _last_name(node: ast.AST | None) -> str:
    """``bus`` of ``bus``, ``self.bus``, ``bus(...)`` and ``can.bus``; else empty."""
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


#: Functions of ``tx_gate`` for the one or two places that may hold the ECM without a turn.
_BY_HAND = frozenset(
    {
        "claim_ecm_session",
        "release_ecm_session",
        "reset_ecm_session_claims",
        "keep_for_repair",
        "end_repair",
    }
)


def _is_bus(node: ast.AST | None, known: set[str]) -> bool:
    """By name: ``bus``, ``self._bus``, ``open_bus()``, ``bus_factory(...)``, ``can.BusABC``."""
    name = _last_name(node)
    return name in known or name.lower().endswith(("bus", "bus_factory", "busabc"))


def _bus_names(nodes: list[ast.AST]) -> set[str]:
    """The other names this file gives a bus: ``b = self._bus``, ``with bus_factory(c) as b``,
    ``b: can.BusABC``."""
    pairs: list[tuple[ast.AST, ast.AST | None]] = []
    for node in nodes:
        if isinstance(node, ast.Assign):
            pairs += [(target, node.value) for target in node.targets]
        elif isinstance(node, ast.AnnAssign):
            pairs += [(node.target, node.value), (node.target, node.annotation)]
        elif isinstance(node, ast.NamedExpr):
            pairs.append((node.target, node.value))
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            pairs.append((node.optional_vars, node.context_expr))
        elif isinstance(node, ast.arg):
            pairs.append((ast.Name(node.arg), node.annotation))
    known: set[str] = set()
    for _ in range(2):  # an alias of an alias
        known |= {_last_name(target) for target, value in pairs if _is_bus(value, known)}
    return known - {""}


def _ecm_link_by_hand(rel: str, text: str) -> list[Hit]:
    """A claim named, a private of ``tx_gate`` reached into, or a frame put on a bus.

    Goes by names within one file. A bus passed on under a name and type that say nothing
    (``def go(x): x.send(m)``) or kept in a list is not seen."""
    if not any(word in text for word in (*_BY_HAND, "tx_gate", "send")):
        return []
    tree = _parse(text)
    nodes = list(ast.walk(tree)) if tree else []
    gates = {"tx_gate"} | {
        alias.asname
        for node in nodes
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
        if alias.asname and alias.name.split(".")[-1] == "tx_gate"
    }
    buses = _bus_names(nodes) if "send" in text else set()

    def by_hand(node: ast.AST) -> bool:
        if isinstance(node, ast.ImportFrom):
            gate = (node.module or "").split(".")[-1] == "tx_gate"
            return any(
                alias.name in _BY_HAND or (gate and alias.name.startswith("_"))
                for alias in node.names
            )
        if isinstance(node, ast.Attribute):
            return (
                node.attr in _BY_HAND
                or (node.attr.startswith("_") and _last_name(node.value) in gates)
                or node.attr == "send_periodic"
                or (node.attr == "send" and _is_bus(node.value, buses))
            )
        if isinstance(node, ast.Call) and _last_name(node) == "getattr" and node.args:
            named = node.args[1] if len(node.args) > 1 else None
            asks = named.value if isinstance(named, ast.Constant) else None
            return _last_name(node.args[0]) in gates or (
                asks in ("send", "send_periodic") and _is_bus(node.args[0], buses)
            )
        return False

    lines = text.splitlines()
    return [(n.lineno, lines[n.lineno - 1].strip()) for n in nodes if by_hand(n)]  # type: ignore[attr-defined]


def _slow_frame_rows(rel: str, text: str) -> list[Hit]:
    """``.iterrows()`` and ``.apply(..., axis=1)``: a Python call per row."""
    if "iterrows" not in text and not ("apply" in text and "axis" in text):
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr == "iterrows":
            hits.append((node.lineno, ".iterrows()"))
        elif node.func.attr == "apply":
            axis = [k.value for k in node.keywords if k.arg == "axis"]
            axis += [arg for arg in node.args[1:2]]
            if any(isinstance(a, ast.Constant) and a.value in (1, "columns") for a in axis):
                hits.append((node.lineno, ".apply(..., axis=1)"))
    return hits


def _dir_listing(node: ast.AST) -> str | None:
    """The receiver of ``X.iterdir()`` or ``X.glob("20...")``, else ``None``."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return None
    attr = node.func.attr
    if attr == "iterdir":
        return ast.unparse(node.func.value)
    if attr in ("glob", "rglob") and node.args:
        first = node.args[0]
        if isinstance(first, ast.Constant) and str(first.value).startswith("20"):
            return ast.unparse(node.func.value)
    return None


def _listing_of(arg: ast.AST) -> bool:
    """Is ``arg`` a directory listing, bare or filtered by a comprehension?

    A comprehension that keeps only files, or only some suffix, is listing
    files, not session directories.
    """
    if _dir_listing(arg):
        return True
    if isinstance(arg, ast.GeneratorExp | ast.ListComp):
        for gen in arg.generators:
            if _dir_listing(gen.iter) is None:
                continue
            conditions = " ".join(ast.unparse(c) for c in gen.ifs)
            return "is_file" not in conditions and "suffix" not in conditions
    return False


def _sessions_ordered_by_name(rel: str, text: str) -> list[Hit]:
    """``sorted`` / ``max`` / ``min`` over a directory listing, ordered by name.

    ``key=`` that is not about the name (``publish.py``'s ``order``) is fine;
    ``key=lambda p: p.name`` is the same bug spelled longer.
    """
    if not ("iterdir" in text or re.search(r"glob\(\s*[\"']20", text)):
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("sorted", "max", "min")
            and node.args
            and _listing_of(node.args[0])
        ):
            continue
        keys = [ast.unparse(k.value) for k in node.keywords if k.arg == "key"]
        if keys and ".name" not in keys[0]:
            continue
        hits.append((node.lineno, f"{node.func.id}(<directory listing>)"))
    return hits


_TEST_IMPORT_HINTS = (
    "tests.test_",
    "import test_",
    "from tests import",
    "from . import",
    "from test_",
)


# Script strings are read by line; a ``;``-joined statement counts, and so do
# all three import spellings the AST check above refuses.
_TEST_IMPORT_LINE = re.compile(
    r"(?:^|;)\s*(?:from tests\.(test_\w+) import|import tests\.(test_\w+)"
    r"|from tests import (test_\w+))"
)


def _imports_another_test(rel: str, text: str) -> list[Hit]:
    """Each from tests.test_x import, from tests import test_x, import tests.test_x."""
    if not any(hint in text for hint in _TEST_IMPORT_HINTS):
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.startswith(("tests.test_", "test_")) or (
                module in ("tests", "") and any(a.name.startswith("test_") for a in node.names)
            ):
                hits.append((node.lineno, f"from {'.' * node.level}{module} import ..."))
        elif isinstance(node, ast.Import) and any(
            a.name.startswith(("tests.test_", "test_")) for a in node.names
        ):
            hits.append((node.lineno, "import tests.test_..."))
    # A script a test hands to a subprocess is text, not an ImportNode: it imports a provider
    # the same way. A test's own module is the one thing such a script may import.
    own = rel.rsplit("/", 1)[-1].removesuffix(".py")
    seen = {line for line, _ in hits}
    for number, line in enumerate(text.splitlines(), 1):
        for found in _TEST_IMPORT_LINE.finditer(line):
            name = found.group(1) or found.group(2) or found.group(3)
            if number not in seen and name != own:
                hits.append((number, "import of another test module inside a script string"))
                break
    return sorted(hits)


def _located(pattern: re.Pattern[str], label: str) -> Finder:
    """A finder reporting each match of a multi-line ``pattern`` at its first line."""

    def find(rel: str, text: str) -> list[Hit]:
        return [(text.count("\n", 0, m.start()) + 1, label) for m in pattern.finditer(text)]

    return find


def _is_exception_class(node: ast.ClassDef) -> bool:
    """A class with a base named ``*Error``, ``*Exception`` or ``*Refusal``."""
    for base in node.bases:
        name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
        if name.endswith(("Error", "Exception", "Refusal")):
            return True
    return False


def _hand_written_reason(rel: str, text: str) -> list[Hit]:
    """``self.reason = ...`` in an exception class: the base's job (R24.1)."""
    if "self.reason" not in text:
        return []
    tree = _parse(text)
    hits: dict[int, str] = {}
    for node in ast.walk(tree) if tree else ():
        if not (isinstance(node, ast.ClassDef) and _is_exception_class(node)):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Assign | ast.AnnAssign):
                continue
            for target in sub.targets if isinstance(sub, ast.Assign) else [sub.target]:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == "reason"
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                ):
                    hits[sub.lineno] = f"self.reason = ... in {node.name}"
    return sorted(hits.items())


def _is_status_attribute(node: ast.expr | None, name: str, attribute: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attribute
        and isinstance(node.value, ast.Name)
        and node.value.id == name
    )


def _remap_only_http_exception(rel: str, text: str) -> list[Hit]:
    """``except X as exc: raise HTTPException(exc.status, exc.detail)`` and nothing else."""
    if "HTTPException" not in text:
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if not (isinstance(node, ast.ExceptHandler) and node.name and len(node.body) == 1):
            continue
        raised = node.body[0]
        if not (
            isinstance(raised, ast.Raise)
            and isinstance(raised.exc, ast.Call)
            and isinstance(raised.exc.func, ast.Name)
            and raised.exc.func.id == "HTTPException"
        ):
            continue
        call = raised.exc
        keywords = {k.arg: k.value for k in call.keywords}
        status = call.args[0] if call.args else keywords.get("status_code")
        detail = call.args[1] if len(call.args) > 1 else keywords.get("detail")
        if len(call.args) + len(keywords) == 2 and (
            _is_status_attribute(status, node.name, "status")
            and _is_status_attribute(detail, node.name, "detail")
        ):
            hits.append((node.lineno, f"except ... as {node.name}: raise HTTPException(...)"))
    return sorted(hits)


#: ``EXAMPLE_YAML = ...`` / ``EXAMPLE_YAML: Path = ...`` in column 0 (module level), or the path
#: spelled out: ``<repo root> / "canary.example.yaml"`` or the cwd-relative
#: ``Path("canary.example.yaml")``.
_EXAMPLE_YAML_ASSIGNMENT = re.compile(
    r"^EXAMPLE_YAML\s*(?::[^=\n]+)?=(?!=)"
    r"""|\b(?:REPO_ROOT|REPO)\s*/\s*["']canary\.example\.yaml["']"""
    r"""|\bPath\(\s*["']canary\.example\.yaml["']\s*\)""",
    re.MULTILINE,
)
#: ``Path(__file__)`` then any ``.resolve()`` / ``.absolute()`` calls, then ``.parents[1]`` or
#: ``.parent.parent`` (the same directory), possibly spread over lines inside parentheses.
_FILE_PARENTS_ONE = re.compile(
    r"Path\(\s*__file__\s*\)(?:\s*\.\s*\w+\(\s*\))*\s*"
    r"(?:\.\s*parents\s*\[\s*1\s*\]|\.\s*parent\s*\.\s*parent\b)"
)


#: ``{"Authorization": "Bearer secret"}``, either quote style: the default control token's header.
_BEARER_SECRET_HEADER = re.compile(r"""["']Authorization["']\s*:\s*["']Bearer secret["']""")

#: What a zero-argument function returns when it only loads the example config: the spellings
#: 26 test files used (R30.8) -- ``example_config()``, ``example_config(EXAMPLE_YAML)``,
#: ``CanaryConfig.from_yaml(EXAMPLE_YAML)`` and any of them over a literal
#: ``canary.example.yaml`` path.
_EXAMPLE_CONFIG_LOAD = re.compile(
    r"(?:example_config|CanaryConfig\.from_yaml)\((?:EXAMPLE_YAML|.*canary\.example\.yaml.*)?\)"
)


def _example_config_wrapper(rel: str, text: str) -> list[Hit]:
    """A module-level ``def f():`` whose whole body is ``return <load of the example config>``."""
    tree = _parse(text)
    hits: list[Hit] = []
    for node in tree.body if tree else ():
        if (
            isinstance(node, ast.FunctionDef)
            and not node.args.args
            and not node.args.kwonlyargs
            and len(node.body) == 1
            and isinstance(node.body[0], ast.Return)
            and node.body[0].value is not None
            and _EXAMPLE_CONFIG_LOAD.fullmatch(ast.unparse(node.body[0].value))
        ):
            hits.append((node.lineno, f"def {node.name}(): return <the example config>"))
    return hits


#: A class that is a clock by name or by what it answers.
_CLOCK_NAME = re.compile(r"(?:clock|ticker|fake_?time)$", re.IGNORECASE)
#: The methods a clock stand-in answers to (``time.monotonic``, ``time.perf_counter``).
_CLOCK_METHODS = frozenset({"monotonic", "perf_counter"})


def _hand_rolled_clock(rel: str, text: str) -> list[Hit]:
    """A class in a test file that is a clock but does not extend ``tests.fakes.FakeClock``.

    A clock is a class whose name ends like one (``Clock``, ``_FakeClock``, ``SteppedClock``,
    ``Ticker``; not ``ClockedBus``) or one that answers ``monotonic()`` / ``perf_counter()``.
    Extending a base whose name carries ``Clock`` is how a test adds behaviour to the shared
    one.

    Blind spots, left on purpose: a closure standing in for a clock (``ticks = iter(...)``,
    ``monotonic=lambda: next(ticks)``), a ``SimpleNamespace(monotonic=...)``, a class with
    neither such a name nor such a method, and a clock built by ``type(...)``.
    """
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if not isinstance(node, ast.ClassDef):
            continue
        bases = [ast.unparse(base) for base in node.bases]
        if any("clock" in base.lower() for base in bases):
            continue
        methods = {
            member.name
            for member in node.body
            if isinstance(member, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        if _CLOCK_NAME.search(node.name) or methods & _CLOCK_METHODS:
            hits.append((node.lineno, f"class {node.name}"))
    return sorted(hits)


#: The names the per-file session writers went by: ``_write_session`` (19 copies, R30.9) and
#: ``_write_obd_session`` (three).
_SESSION_WRITER_NAMES = frozenset({"_write_session", "_write_obd_session"})


def _session_writer(rel: str, text: str) -> list[Hit]:
    """A ``def _write_session`` / ``def _write_obd_session``, at any depth.

    Blind spot, left on purpose: a copy under another name (``_make_session``,
    ``_write_driving_session``). About forty scenario builders in ``tests/`` carry such
    names and write sessions of a different shape, so a name pattern wide enough to catch a
    renamed copy would flag them all; ``tests.builders.write_session`` is where a new one
    starts.
    """
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name in _SESSION_WRITER_NAMES
        ):
            hits.append((node.lineno, f"def {node.name}"))
    return sorted(hits)


def _is_client_attribute(node: ast.expr) -> bool:
    """``x._client`` for any receiver but ``self`` (a class setting up its own)."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "_client"
        and not (isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"))
    )


def _client_swap(rel: str, text: str) -> list[Hit]:
    """An assignment to ``<object>._client``, or ``setattr`` / ``patch.object`` of ``"_client"``.

    Blind spots, left on purpose: ``vars(obj)["_client"] = ...`` / ``obj.__dict__.update(...)``,
    and an attribute name held in a variable.
    """
    if "_client" not in text:
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(_is_client_attribute(t) for t in targets):
                hits.append((node.lineno, f"{ast.unparse(targets[0])} = ..."))
        elif isinstance(node, ast.Call):
            name = (
                node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            )
            if name in ("setattr", "object") and any(
                isinstance(arg, ast.Constant) and arg.value == "_client" for arg in node.args[1:2]
            ):
                hits.append((node.lineno, f"{name}(..., '_client', ...)"))
    return sorted(hits)


_SCOPE_CONFIG_CALL = re.compile(r"\bscope_config\(")


def _scope_config_call(rel: str, text: str) -> list[Hit]:
    """A call to ``scope_config(...)``, bare or as ``module.scope_config(...)``.

    Python is read as an AST, so a docstring or comment naming it is not a hit;
    anything else (a shell script's Python heredoc) is read by line.
    """
    if not rel.endswith(".py"):
        return _regex_finder(_SCOPE_CONFIG_CALL.pattern)(rel, text)
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name == "scope_config":
                hits.append((node.lineno, "scope_config(...)"))
    return sorted(hits)


#: The slugs a tool must never default to: the directories under ``data/`` that are
#: vehicle profiles (they hold the vehicle's AFR calibration), and the platform
#: ids under ``data/platforms/`` (a generation, e.g. ``nissan-xterra-n50``).
def _vehicle_slugs() -> frozenset[str]:
    data = REPO_ROOT / "data"
    profiles = {d.name for d in data.iterdir() if (d / "afr_calibration.yaml").is_file()}
    platforms = {d.name for d in (data / "platforms").iterdir() if d.is_dir()}
    return frozenset(profiles | platforms)


_DEFAULT_NAME = re.compile(r"^(DEFAULT|PROFILE|SESSION)", re.IGNORECASE)


def _names_a_vehicle(node: ast.AST, constants: frozenset[str] = frozenset()) -> str | None:
    """The first string constant under ``node`` that is a vehicle slug or reads from
    the operator's ``canary-data`` home, or a module constant (``constants``) that
    holds one: ``default=DEFAULT_PROFILE`` is as much a default as the literal."""
    slugs = _vehicle_slugs()
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in constants:
            return child.id
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            value = child.value
            if "canary-data" in value or any(slug in value for slug in slugs):
                return value
    return None


def _vehicle_default(rel: str, text: str) -> list[Hit]:
    """A tool or script's default naming a vehicle slug, a platform id or the
    operator's ``canary-data`` directory (R30.4), in any of these forms: an
    argparse ``default=`` or ``set_defaults(...)``; a function parameter default;
    a class-body field default (a dataclass); an assignment to a ``DEFAULT_*`` /
    ``PROFILE*`` / ``SESSION*`` name, plain or annotated; and a use of any
    module-level constant that holds one of those values as one of the above.

    Known blind spots, left on purpose: a value built by string concatenation or
    an f-string over the slug's parts, an ``os.environ`` fallback, and ``.sh``
    files (``scripts/e06_pi_bench.sh``'s ``E06_SESSION``)."""
    tree = _parse(text)
    if tree is None:
        return []
    constants = frozenset(
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name) and _names_a_vehicle(node.value) is not None
    )
    hits: list[Hit] = []

    def hit(node: ast.AST, what: str, found: str) -> None:
        hits.append((getattr(node, "lineno", 0), f"{what}...{found}..."))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) in {
            "add_argument",
            "set_defaults",
        }:
            for keyword in node.keywords:
                if node.func.attr == "add_argument" and keyword.arg != "default":  # type: ignore[attr-defined]
                    continue
                if found := _names_a_vehicle(keyword.value, constants):
                    hit(node, f"{node.func.attr}({keyword.arg}=", found)  # type: ignore[attr-defined]
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for default in [*node.args.defaults, *filter(None, node.args.kw_defaults)]:
                if found := _names_a_vehicle(default, constants):
                    hit(default, f"def {node.name}(default=", found)
        elif isinstance(node, ast.ClassDef):
            for member in node.body:
                value = getattr(member, "value", None)
                if isinstance(member, ast.Assign | ast.AnnAssign) and value is not None:
                    if found := _names_a_vehicle(value, constants):
                        hit(member, f"class {node.name} field = ", found)
        elif isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and _DEFAULT_NAME.match(t.id) for t in targets):
                if found := _names_a_vehicle(node.value):
                    hit(node, f"{ast.unparse(targets[0])} = ", found)
    return sorted(set(hits))


# --- R25: one kit, one source vocabulary, one nearest-breakpoint rule -----


def _base_name(base: ast.expr) -> str:
    return base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")


#: What a kit holds besides its contract (``twin_runner.TwinKit``).
_KIT_FIELDS = frozenset(
    {"model_sha256", "rom_map", "twin", "twin_sha256", "viewer", "plant", "delay"}
)


def _restated_kit_type(rel: str, text: str) -> list[Hit]:
    """A class that declares four or more of ``TwinKit``'s fields without deriving it."""
    if "viewer" not in text or "delay" not in text:
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if not isinstance(node, ast.ClassDef):
            continue
        declared = {
            stmt.target.id
            for stmt in node.body
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
        }
        if len(declared & _KIT_FIELDS) >= 4 and not any(
            _base_name(b) == "TwinKit" for b in node.bases
        ):
            hits.append((node.lineno, f"class {node.name} restates TwinKit's fields"))
    return sorted(hits)


_KIT_LOADER_NAME = re.compile(r"^load_(?:\w+_)?kit$")


def _kit_loader(rel: str, text: str) -> list[Hit]:
    """``def load_kit`` / ``def load_<x>_kit``: a function that builds a kit."""
    if "kit" not in text:
        return []
    tree = _parse(text)
    walked = ast.walk(tree) if tree else ()
    return sorted(
        (node.lineno, f"def {node.name}")
        for node in walked
        if isinstance(node, ast.FunctionDef) and _KIT_LOADER_NAME.match(node.name)
    )


#: Where each operating-point type lives; one of the same name anywhere else is a copy.
_POINT_TYPE_HOMES = {
    "DesignPoint": "src/analysis/sim_design.py",
    "OperatingPoint": "src/analysis/paired_scenarios.py",
    "McPoint": "src/analysis/sim_montecarlo.py",
}


def _operating_point_type_elsewhere(rel: str, text: str) -> list[Hit]:
    if not any(name in text for name in _POINT_TYPE_HOMES):
        return []
    tree = _parse(text)
    walked = ast.walk(tree) if tree else ()
    return sorted(
        (node.lineno, f"class {node.name}")
        for node in walked
        if isinstance(node, ast.ClassDef) and _POINT_TYPE_HOMES.get(node.name, rel) != rel
    )


#: The labels a point's MAP, rail and battery may come from (``paired_scenarios``).
_POINT_SOURCE_WORDS = frozenset(
    {"stated", "measured", "working_assumption", "unmeasured", "plant_model"}
)


def _point_source_literal(rel: str, text: str) -> list[Hit]:
    """A ``Literal[...]`` naming two or more of the point-source labels."""
    if "Literal[" not in text:
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if not (isinstance(node, ast.Subscript) and _base_name(node.value) == "Literal"):
            continue
        members = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        words = {
            m.value for m in members if isinstance(m, ast.Constant) and isinstance(m.value, str)
        }
        if len(words & _POINT_SOURCE_WORDS) >= 2:
            hits.append((node.lineno, f"Literal{sorted(words)}"))
    return sorted(hits)


_NEAREST_NAME = re.compile(r"^nearest_(?:cell_)?(?:index|breakpoint)")


def _nearest_breakpoint_derived(rel: str, text: str) -> list[Hit]:
    """A ``nearest_*`` function, or a comparison of an axis hit's numerator with its span."""
    if "nearest" not in text and "numerator" not in text:
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if isinstance(node, ast.FunctionDef) and _NEAREST_NAME.match(node.name):
            hits.append((node.lineno, f"def {node.name}"))
        elif isinstance(node, ast.Compare):
            attributes = {a.attr for a in ast.walk(node) if isinstance(a, ast.Attribute)}
            if {"numerator", "span"} <= attributes:
                hits.append((node.lineno, "numerator compared with span"))
    return sorted(hits)


def _evidence_built_by_hand(rel: str, text: str) -> list[Hit]:
    """A call of the memory ``Evidence(...)``: a module assembling its own envelope."""
    if "Evidence(" not in text or "src.evidence" not in text:
        return []
    tree = _parse(text)
    return sorted(
        (node.lineno, "Evidence(...)")
        for node in (ast.walk(tree) if tree else ())
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Evidence"
    )


def _session_window_reread(rel: str, text: str) -> list[Hit]:
    """A function reading both a session's footer span and its name's start time."""
    if "session_footer_span" not in text or "session_started_at" not in text:
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if isinstance(node, ast.FunctionDef):
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            if {"session_footer_span", "session_started_at"} <= names:
                hits.append((node.lineno, f"def {node.name}"))
    return sorted(hits)


GIT_SUBPROCESS_CALLS = frozenset({"run", "check_output", "check_call", "call", "Popen"})


def _git_subprocess(rel: str, text: str) -> list[Hit]:
    """``subprocess.run(["git", ...])`` (or ``check_output``, ``Popen``, ...): a private git
    wrapper written at the call site."""
    if "subprocess" not in text or not re.search(r"""["']git["']""", text):
        return []
    tree = _parse(text)
    if tree is None:
        return []
    hits: list[Hit] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in GIT_SUBPROCESS_CALLS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
            and node.args
        ):
            continue
        argv = node.args[0]
        if (
            isinstance(argv, ast.List | ast.Tuple)
            and argv.elts
            and isinstance(argv.elts[0], ast.Constant)
            and argv.elts[0].value == "git"
        ):
            hits.append((node.lineno, f'subprocess.{node.func.attr}(["git", ...])'))
    return hits


#: What ``logging`` refuses in ``extra=``: every attribute a record already has.
RESERVED_LOG_KEYS = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


def _reserved_log_key(rel: str, text: str) -> list[Hit]:
    tree = _parse(text)
    if tree is None:
        return []
    return [
        (key.lineno, f'extra={{"{key.value}": ...}}')
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "extra" and isinstance(keyword.value, ast.Dict)
        for key in keyword.value.keys
        if isinstance(key, ast.Constant)
        and isinstance(key.value, str)
        and key.value in RESERVED_LOG_KEYS
    ]


def _range_validator_copy(rel: str, text: str) -> list[Hit]:
    """A module-level ``_byte`` / ``_word`` / ``_whole`` / ``_whole_word`` function, or its own
    ``BYTE_MAX`` / ``WORD_MAX``: the range check the ECM decoders share."""
    if "BYTE_MAX" not in text and "WORD_MAX" not in text and "def _" not in text:
        return []
    tree = _parse(text)
    if tree is None:
        return []
    hits: list[Hit] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in {
            "_byte",
            "_word",
            "_whole",
            "_whole_word",
        }:
            hits.append((node.lineno, f"def {node.name}"))
        names = (
            [t.id for t in node.targets if isinstance(t, ast.Name)]
            if isinstance(node, ast.Assign)
            else [node.target.id]
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
            else []
        )
        hits.extend((node.lineno, f"{n} = ...") for n in names if n in {"BYTE_MAX", "WORD_MAX"})
    return hits


# --- the rules ------------------------------------------------------------


def _local_strict_base(rel: str, text: str) -> list[Hit]:
    """A schema base written out in a module instead of ``src.strict_model``.

    Two shapes: a class named ``_Strict`` / ``Strict`` / ``StrictModel``, and a
    class deriving straight from ``BaseModel`` whose own ``model_config`` sets
    ``extra="forbid"`` (a hand-written strict base, however it is named)."""
    tree = _parse(text)
    if tree is None or "BaseModel" not in text and "Strict" not in text:
        return []
    hits: list[Hit] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        if re.fullmatch(r"_?Strict(?:Model)?", node.name):
            hits.append((node.lineno, f"class {node.name}"))
            continue
        plain = any(
            (isinstance(b, ast.Name) and b.id == "BaseModel")
            or (isinstance(b, ast.Attribute) and b.attr == "BaseModel")
            for b in node.bases
        )
        if not plain:
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "model_config" for t in stmt.targets
            ):
                config = ast.dump(stmt.value)
                if "forbid" in config:
                    hits.append((node.lineno, f"class {node.name}(BaseModel) forbids extra keys"))
    return hits


def _behavior_models_if_exists(rel: str, text: str) -> list[Hit]:
    """``load_behavior_models(p) if p.exists() else None``, in either order."""
    if "load_behavior_models(" not in text:
        return []
    tree = _parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree) if tree else ():
        if not isinstance(node, ast.IfExp):
            continue
        branches = (node.body, node.orelse)
        loads = any(
            isinstance(b, ast.Call)
            and isinstance(b.func, ast.Name | ast.Attribute)
            and (b.func.id if isinstance(b.func, ast.Name) else b.func.attr)
            == "load_behavior_models"
            for b in branches
        )
        if loads and any(isinstance(b, ast.Constant) and b.value is None for b in branches):
            hits.append((node.lineno, "load_behavior_models(...) if ... else None"))
    return hits


RULES: tuple[Rule, ...] = (
    Rule(
        name="parquet-glob-literal",
        why=(
            "the session chunk pattern is src.storage.session_files.PARQUET_PATTERN; a literal "
            '"telemetry-*.parquet" is a second copy that a rename of the chunk files would miss '
            "(R24.8; migrate a call site by importing the constant, then drop it from the "
            "allowlist)"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_regex_finder(r"""["']telemetry-\*\.parquet["']"""),
        exempt=lambda rel: rel == "src/storage/session_files.py",
        allowed={
            **_grant(
                "a literal copy of PARQUET_PATTERN from before the constant was adopted; not "
                "yet migrated (R24.8 does not migrate call sites)",
                {
                    "scripts/classify_sessions.py": 1,
                    "scripts/inventory_cold_starts.py": 2,
                    "src/analysis/behavior_input_inventory.py": 2,
                    "src/analysis/behavior_validation_schema.py": 1,
                    "src/analysis/broadcast_discovery.py": 1,
                    "src/analysis/delivery_evidence.py": 1,
                    "src/preprocessing/drives.py": 2,
                    "src/storage/broadcast_storage.py": 2,
                    "src/storage/sidecar.py": 1,
                    "src/validation/evidence.py": 1,
                    "tools/fuel_comp_fit.py": 2,
                    "tools/fuel_comp_samples.py": 1,
                    "tools/log_to_parquet.py": 1,
                    "tools/make_ground_truth_fixture.py": 2,
                    "tools/make_investigation_cases.py": 2,
                    "tools/make_replay_fixture.py": 2,
                    "tools/migrate_channel_names.py": 1,
                    "tools/pull_report.py": 1,
                    "tools/replay_event_diff.py": 1,
                },
            ),
        },
        bad='chunks = sorted(d.glob("telemetry-*.parquet"))\n',
        good=(
            "from src.storage.session_files import PARQUET_PATTERN\n"
            "chunks = sorted(d.glob(PARQUET_PATTERN))\n"
        ),
    ),
    Rule(
        name="include-router-builds-every-route-twice",
        why=(
            "app.include_router copies every route it is given, which was over half the cost of "
            "create_app and is paid by each test that builds the app; mount a router with "
            "src.dashboard.app_context.mount_router (2026-12-29)"
        ),
        roots=("src",),
        suffixes=(".py",),
        find=_regex_finder(r"\b\w+\.include_router\("),
        allowed={},
        bad="    app.include_router(router)\n",
        good="    mount_router(app, router)\n",
        exempt=lambda rel: rel == "src/dashboard/app_context.py",
    ),
    Rule(
        name="per-row-dataframe-python",
        why=(
            ".iterrows() and .apply(axis=1) run Python once per row: ~100x slower than the "
            "vectorised form on a session frame. Read the columns as lists (df[name].tolist()) "
            "or use itertuples(); the last two loops, in collection/replay.py and "
            "decode/dids.py, went in R23.5 (replay 9x, DID decode 5x faster) and this has "
            "been found three times, so nothing under src/ is allowed one any more"
        ),
        roots=("src",),
        suffixes=(".py",),
        find=_slow_frame_rows,
        allowed={},
        bad=(
            "for _, row in frame.iterrows():\n    pass\n"
            "frame.apply(f, axis=1)\nframe.apply(f, axis='columns')\n"
        ),
        good="frame.apply(f)\nframe.apply(f, axis=0)\nfor row in frame.itertuples():\n    pass\n",
    ),
    Rule(
        name="sessions-ordered-by-directory-name",
        why=(
            "never order sessions by directory name: captures carry prefixes (_capture-, "
            "_tuning-), so name order sorts by prefix first and a capture a month later "
            'compares as "earlier" (AGENTS.md, re-derived four times). Use '
            "src.storage.sessions.session_started_at / latest_session / iter_sessions"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_sessions_ordered_by_name,
        allowed={
            **_grant(
                "backfills each session independently; nothing takes a first or last",
                {
                    "scripts/backfill_rolling_circumference.py": 1,
                },
            ),
            **_grant(
                "catalog discovery: every directory is indexed independently; nothing takes a "
                "first or last",
                {
                    "scripts/catalog.py": 2,
                },
            ),
            **_grant(
                "classifies and quarantines every session independently; nothing takes a first "
                "or last",
                {
                    "scripts/classify_sessions.py": 1,
                },
            ),
            **_grant(
                "sibling-session search: every directory is kept or dropped by its own parsed "
                "start time (session_started_at); the name order is only for a stable list",
                {
                    "src/preprocessing/drives.py": 1,
                },
            ),
            **_grant(
                "discover_sessions, the training listing: _-prefixed captures are excluded, so "
                "the remaining names are bare timestamps and name order is time order",
                {
                    "src/preprocessing/session_reader.py": 1,
                },
            ),
            **_grant(
                "the retention tick judges each directory alone by its own parsed start "
                "(_live_started_at); nothing takes a first or last from the list",
                {
                    "src/storage/retention.py": 2,
                },
            ),
            **_grant(
                "audit visits every session; no first or last taken at the listing (downstream "
                "use not reviewed)",
                {
                    "tools/audit_artifact_lineage.py": 1,
                },
            ),
            **_grant(
                "hands the list to the change-detection report in name order; whether the "
                "report assumes time order is not verified (candidate for iter_sessions)",
                {
                    "tools/change_detection_report.py": 1,
                },
            ),
            **_grant(
                "corpus report lists sessions in name order; not time-ordered across capture "
                "prefixes (candidate for iter_sessions)",
                {
                    "tools/corpus_report.py": 1,
                },
            ),
        },
        bad=(
            "newest = max(root.iterdir())\n"
            "found = sorted(p for p in root.iterdir() if p.is_dir())\n"
            "last = sorted(root.glob('20*'))\n"
            "by = sorted(root.iterdir(), key=lambda p: p.name)\n"
        ),
        good=(
            "files = sorted(p for p in d.iterdir() if p.is_file() and p.suffix == '.bin')\n"
            "chunks = sorted(d.glob(PARQUET_PATTERN))\n"
            "by = sorted(d.iterdir(), key=order)\n"
        ),
    ),
    Rule(
        name="dashboard-setinterval",
        why=(
            "hand-rolled setInterval polling overlaps its own requests and leaks a timer per "
            "copy (R08.9 removed it; R28.3 found it regrown). Use hooks/usePolling, hooks/useNow "
            "or useControlResource; hooks/ itself (useTagQueue's flush is a queue, not a poll) "
            "and test files are exempt"
        ),
        roots=("src/dashboard/static/src",),
        suffixes=(".ts", ".tsx"),
        find=_regex_finder(r"\bsetInterval\s*\(", skip_comments=True),
        exempt=lambda rel: (
            "/hooks/" in rel
            or re.search(r"\.(test|spec)\.tsx?$", rel) is not None
            or "/__tests__/" in rel
        ),
        allowed={
            **_grant(
                "an alarm-rule evaluator tick (reads the live channels each second); neither a "
                "fetch nor a clock",
                {
                    "src/dashboard/static/src/panels/AlarmsPanel.tsx": 1,
                },
            ),
        },
        bad="const id = window.setInterval(() => tick(), 1000);\n",
        good="// do not use setInterval(\nconst now = useNow(1000);\n",
    ),
    Rule(
        name="tests-import-other-tests",
        why=(
            "a test module is not a library: each import re-executes the provider and a rename "
            "there breaks every importer (R07.5 closed at zero, R30.2 found 58 files and closed "
            "it again). Put the builder in a plain tests/*_builders.py module (tests/configs.py, "
            "tests/builders.py, tests/sim_builders.py) under a public name"
        ),
        roots=("tests",),
        suffixes=(".py",),
        find=_imports_another_test,
        allowed={},
        bad=(
            "from tests.test_a import x\nfrom tests import test_b\nimport tests.test_c\n"
            "def f():\n    from tests.test_d import y\n"
            "SCRIPT = '''\nfrom tests.test_e import z\n'''\n"
        ),
        good=(
            "from tests.configs import isolated_config\n"
            "from tests import configs\nimport tests.builders\n"
        ),
    ),
    Rule(
        name="tests-redefine-example-yaml",
        why=(
            "tests/configs.py exports EXAMPLE_YAML; 60 files defined their own in five spellings "
            "and 41 spelled the path out again or read it from the working directory (R30.8, "
            "closed at zero). Import it from tests.configs, or use the example_config fixture"
        ),
        roots=("tests",),
        suffixes=(".py",),
        find=_located(
            _EXAMPLE_YAML_ASSIGNMENT, "EXAMPLE_YAML = ... / the example path spelled out"
        ),
        exempt=lambda rel: rel in ("tests/configs.py", "tests/test_source_rules.py"),
        allowed={
            "tests/test_plausibility.py": (
                1,
                "a script string handed to a subprocess that runs with cwd=REPO_ROOT; it cannot "
                "import tests.configs (R30.8)",
            ),
        },
        bad=(
            "EXAMPLE_YAML = REPO / 'canary.example.yaml'\n"
            'def f():\n    return load(REPO_ROOT / "canary.example.yaml")\n'
            "def g():\n    return load(Path('canary.example.yaml'))\n"
        ),
        good=(
            "from tests.configs import EXAMPLE_YAML\ndef f():\n    EXAMPLE_YAML = 1\n"
            "def g():\n    return load(REPO_ROOT / 'canary.pi.example.yaml')\n"
        ),
    ),
    Rule(
        name="tests-recompute-repo-root",
        why=(
            "171 test files recomputed the repo root from Path(__file__) (R30.8, closed at zero); "
            "src.paths.REPO_ROOT exists. Import it, or use the repo_root fixture"
        ),
        roots=("tests",),
        suffixes=(".py",),
        find=_located(_FILE_PARENTS_ONE, "Path(__file__)...parents[1] / .parent.parent"),
        allowed={},
        bad=(
            "REPO = Path(__file__)"
            ".resolve().parents[1]\n"
            "ROOT = (\n    Path(__file__)\n    .resolve()\n    .parents[1]\n)\n"
            "DATA = Path(__file__).resolve()"
            ".parent.parent / 'data'\n"
        ),
        good=(
            "from src.paths import REPO_ROOT\n"
            "here = Path(__file__).resolve().parents[0]\nother = Path(x).parents[1]\n"
        ),
    ),
    Rule(
        name="tests-define-auth-headers",
        why=(
            "16 test files kept their own _auth() and 30 more spelled the header out: "
            '{"Authorization": "Bearer secret"} (R30.8, closed at zero). Use '
            "tests.app.auth_headers(), which carries the token make_app_client() serves with"
        ),
        roots=("tests",),
        suffixes=(".py",),
        find=_regex_finder(_BEARER_SECRET_HEADER.pattern),
        exempt=lambda rel: rel in ("tests/app.py", "tests/test_source_rules.py"),
        allowed={},
        bad=(
            'def _auth():\n    return {"Authorization": "Bearer secret"}\n'
            "h = {'Authorization': 'Bearer secret'}\n"
        ),
        good=(
            "from tests.app import auth_headers\n"
            'h = {"Authorization": f"Bearer {token}"}\n'
            'assert request.headers["authorization"] == "Bearer secret"\n'
        ),
    ),
    Rule(
        name="tests-wrap-the-example-config",
        why=(
            "26 test files defined a function that only loads canary.example.yaml (R30.8). "
            "Call tests.configs.example_config() (profiles off) or take the example_config "
            "fixture; a per-file @pytest.fixture named config over it is allowed where it "
            "stands, never a new one"
        ),
        roots=("tests",),
        suffixes=(".py",),
        find=_example_config_wrapper,
        exempt=lambda rel: rel in ("tests/configs.py", "tests/conftest.py"),
        allowed={
            **_grant(
                "a per-file `config` fixture over the example config; the tests take it by "
                "that name, so it stays until they take example_config (R30.8)",
                {
                    "tests/test_batched_timing_parity.py": 1,
                    "tests/test_behavior_lifecycle.py": 1,
                    "tests/test_behavior_serving_contracts.py": 1,
                    "tests/test_benchmark_live_pipeline.py": 1,
                    "tests/test_change_only_can_storage.py": 1,
                    "tests/test_decoded_mode_signals.py": 1,
                    "tests/test_did_side_effects.py": 1,
                    "tests/test_feature_pipeline.py": 1,
                    "tests/test_feature_pipeline_incremental.py": 1,
                    "tests/test_imu_live.py": 1,
                    "tests/test_live_feature_source_reset.py": 1,
                    "tests/test_parked_state.py": 1,
                    "tests/test_physical_drives.py": 1,
                    "tests/test_preprocessing_live.py": 1,
                    "tests/test_session_deviations.py": 1,
                    "tests/test_wide_row_ring.py": 1,
                },
            ),
        },
        bad=(
            "def _config() -> CanaryConfig:\n    return example_config(EXAMPLE_YAML)\n"
            "def other():\n    return example_config()\n"
            "def third():\n    return CanaryConfig.from_yaml(EXAMPLE_YAML)\n"
        ),
        good=(
            "def f():\n    return example_config(other_path)\n"
            "def g(tmp_path):\n    return example_config()\n"
            "def h():\n    config = example_config()\n    return config\n"
        ),
    ),
    Rule(
        name="tests-define-fake-clock",
        why=(
            "13 test files defined their own fake clock in eight shapes (R30.9); "
            "tests.fakes.FakeClock is src.validation.scripted_ecu.FakeClock plus the callable, "
            "`now`, `perf_counter` and `asleep` shapes they injected, and "
            "tests.fakes.SteppingClock moves per read. Use one, or extend FakeClock when a "
            "test needs another behaviour (a subclass of a FakeClock is allowed)"
        ),
        roots=("tests",),
        suffixes=(".py",),
        find=_hand_rolled_clock,
        exempt=lambda rel: rel == "tests/fakes.py",
        allowed={
            "tests/hypothesis_builders.py": (
                1,
                "a datetime-valued clock that moves one second per read (the hypothesis "
                "ledger's `now`); FakeClock reads in float seconds (R30.9)",
            ),
            "tests/test_records_to_table.py": (
                1,
                "a datetime-valued clock that counts how often the writer reads it; "
                "FakeClock reads in float seconds and does not count (R30.9)",
            ),
        },
        bad=(
            "class Clock:\n    def __call__(self):\n        return 0.0\n"
            "class _FakeClock:\n    pass\n"
            "class Ticker:\n    pass\n"
            "def f():\n    class Odd:\n        def monotonic(self):\n            return 0.0\n"
        ),
        good=(
            "from tests.fakes import FakeClock\n"
            "class _EndingClock(FakeClock):\n    pass\n"
            "class _ClockedBus:\n    pass\n"
        ),
    ),
    Rule(
        name="tests-define-session-writer",
        why=(
            "`_write_session` was defined 19 times and `_write_obd_session` three (R30.9), each a "
            "loop over TelemetryRecord.obd into write_records_to_parquet. Call "
            "tests.builders.write_session(root, name, channels, n=, start=) with a channel "
            "table (a constant or a function of the row index per channel); a session of "
            "another shape writes its own records"
        ),
        roots=("tests",),
        suffixes=(".py",),
        find=_session_writer,
        allowed={
            "tests/test_broadcast_correlate.py": (
                1,
                "writes frames.log and pids.jsonl, not a parquet session",
            ),
            "tests/test_detector_evaluation_golden.py": (
                1,
                "values drawn from a seeded generator in a fixed order per row and pinned by "
                "golden numbers; the start is an ISO string",
            ),
            "tests/test_disposition_report.py": (
                1,
                "appends one out-of-band RPM cell (a second reading at the same instant) that "
                "a channel table cannot express",
            ),
            "tests/test_evaluate_detectors_script.py": (
                1,
                "values drawn from a seeded generator in a fixed order per row",
            ),
            "tests/test_gps_export.py": (1, "GPS-source records, not OBD"),
            "tests/test_imu_session.py": (
                1,
                "writes recorded pandas series across imu, obd and gps sources into a given "
                "directory",
            ),
            "tests/test_kline_exchange_report_tool.py": (
                1,
                "the records come out of a K-line frame decoder and recorder",
            ),
            "tests/test_migrate_channel_names.py": (
                1,
                "builds the pyarrow table column by column (a pre-rename schema) and a "
                "capture_quality.json sidecar",
            ),
            "tests/test_preprocessing_loader.py": (
                1,
                "takes the record list it writes, mixed sources included; a wrapper over "
                "write_records_to_parquet with a small chunk size",
            ),
        },
        bad=(
            "def _write_session(root):\n    pass\n"
            "def f():\n    def _write_obd_session():\n        pass\n"
        ),
        good=(
            "from tests.builders import write_session\n"
            "def _write_driving_session(root):\n    pass\n"
            "def write_session():\n    pass\n"
        ),
    ),
    Rule(
        name="tests-swap-daemon-client",
        why=(
            "eleven test files built a DaemonClient and then replaced its private `_client` with "
            "a hand-made httpx.AsyncClient (R30.9, closed at zero). Pass the transport: "
            "DaemonClient(url, token, transport=httpx.MockTransport(handler)) or "
            "transport=httpx.ASGITransport(app=app)"
        ),
        roots=("tests",),
        suffixes=(".py",),
        find=_client_swap,
        allowed={},
        bad=(
            "client._client = httpx.AsyncClient()\n"
            "monkeypatch.setattr(client, '_client', x)\n"
            "with patch.object(client, '_client', x):\n    pass\n"
        ),
        good=(
            "class Fake:\n    def __init__(self):\n        self._client = 1\n"
            "client = DaemonClient('http://x', transport=t)\n"
            "setattr(client, 'other', 1)\n"
        ),
    ),
    Rule(
        name="hand-written-refusal-reason",
        why=(
            "an exception that carries a stable `reason` subclasses src.refusal.ReasonedRefusal "
            "(R24.1): the base owns `reason`/`detail` and the pickle rule, and an exception that "
            "wrote its own __init__ without a __reduce__ lost its fields on the trip back from "
            "the workbench's spawn child (E09.2c). Subclass it instead of writing "
            "`self.reason = reason`"
        ),
        roots=("src",),
        suffixes=(".py",),
        find=_hand_written_reason,
        exempt=lambda rel: rel == "src/refusal.py",
        allowed={},
        bad=(
            "class SomeRefusalError(ValueError):\n"
            "    def __init__(self, reason: str, message: str) -> None:\n"
            "        super().__init__(f'{reason}: {message}')\n"
            "        self.reason = reason\n"
        ),
        good=(
            "from src.refusal import ReasonedRefusal\n"
            "class SomeRefusalError(ReasonedRefusal, ValueError):\n"
            "    pass\n"
            "class Tally:\n"
            "    def __init__(self, reason: str) -> None:\n"
            "        self.reason = reason\n"
        ),
    ),
    Rule(
        name="remap-only-http-exception",
        why=(
            "a control refusal is a src.control.status_error.StatusError and create_app registers "
            "one handler that answers it with its own status and body (R29.3): an `except X as "
            "exc: raise HTTPException(exc.status, exc.detail)` block is the hand-written copy of "
            "that handler, and a route that forgot it answered 500. Delete the block; keep one "
            "that changes the status, adds a field or logs"
        ),
        roots=("src",),
        suffixes=(".py",),
        find=_remap_only_http_exception,
        allowed={},
        bad=(
            "try:\n"
            "    run()\n"
            "except Refused as exc:\n"
            "    raise HTTPException(exc.status, exc.detail) from exc\n"
            "try:\n"
            "    run()\n"
            "except Refused as err:\n"
            "    raise HTTPException(status_code=err.status, detail=err.detail) from err\n"
        ),
        good=(
            "try:\n"
            "    run()\n"
            "except Refused as exc:\n"
            "    raise HTTPException(exc.status, {**exc.detail, 'laptop_path': path}) from exc\n"
            "try:\n"
            "    run()\n"
            "except Refused as exc:\n"
            "    log.warning('refused')\n"
            "    raise HTTPException(exc.status, exc.detail) from exc\n"
            "try:\n"
            "    run()\n"
            "except Refused as exc:\n"
            "    raise HTTPException(409, exc.detail) from exc\n"
        ),
    ),
    Rule(
        name="tooling-scopes-its-own-config",
        why=(
            "a script or tool scopes the config it loaded through the one function, "
            "src.vehicle.profiles.scoped_config_for_tooling (scripts: scripts._cli.scoped_config "
            "or load_scoped_config; tools: tools._cli.load_scoped), never scope_config itself "
            "(R30.3): twenty-five call sites each spelled the P02.11 rule (refuse an unscoped "
            "config while profiles are enabled; leave a profiles-disabled one alone) and "
            "tuning_report's copy had dropped the profiles.enabled guard. The daemon's own "
            "scoping (src.main) is in src/, outside this rule; the MCP read tools "
            "(src/mcp_server/tools) load a config file as the scripts do and scope it the "
            "same way, so their twins agree on a profiles-disabled config"
        ),
        roots=("scripts", "tools", "src/mcp_server/tools"),
        suffixes=(".py", ".sh"),
        find=_scope_config_call,
        allowed={},
        bad="scoped = scope_config(config, resolve_profile_for_tooling(config, None))\n",
        good=(
            "scoped = scoped_config_for_tooling(config, None)\n"
            '"""scope_config(config, profile) in a docstring"""\n'
            "# scope_config(config, profile) in a comment\n"
        ),
    ),
    Rule(
        name="tooling-defaults-no-vehicle",
        why=(
            "a tool's --profile is a slug the caller names, and a tool never defaults to one "
            "vehicle or to one operator's ~/canary-data (R30.4): ten tools defaulted to "
            "data/nissan-xterra-2008 and ~/canary-data/sessions/nissan-xterra-2008, so a second "
            "vehicle's data read as the Xterra's unless every call remembered the flag. Take "
            "the flags from tools._cli.add_profile_dir_args (or require --profile) and let "
            "the caller say. Blind spots (docstring of _vehicle_default): string concatenation, "
            "an os.environ fallback, .sh files"
        ),
        roots=("scripts", "tools"),
        suffixes=(".py",),
        find=_vehicle_default,
        allowed={
            "scripts/canary_desk.py": (
                4,
                "DEFAULT_PROFILE and DEFAULT_STATE_DIR, and the two argparse defaults spelled "
                "through them; the desk daemon is an app with its own state "
                "(~/canary-data/desk) and a default vehicle for a fresh desk; keeping them is "
                "the operator's decision (R30.4, 2026-11-16)",
            ),
        },
        bad=(
            'parser.add_argument("--profile", default="nissan-xterra-2008")\n'
            'DEFAULT_PROFILE: str = "nissan-xterra-2008"\n'
            "def run(profile=DEFAULT_PROFILE): ...\n"
        ),
        good=(
            'parser.add_argument("--profile", required=True)\n'
            'MESSAGE = "e.g. nissan-xterra-2008"  # not a default name\n'
            "def run(profile): ...\n"
        ),
    ),
    Rule(
        name="inline-timezone-coercion",
        why=(
            "a naive-versus-aware check on a datetime is written once, in src/timefmt.py "
            "(R24.4): `_aware` was defined 8 times, `_utc` twice and `_iso` 13 times, and the "
            "copies disagreed (some `replace(tzinfo=UTC)` and leave a non-UTC value alone, some "
            "`astimezone(UTC)` and convert), so the same instant was stored with different text "
            "by different writers. Use timefmt.as_utc (naive is UTC, aware is converted), "
            "assume_utc (naive is UTC, an aware value untouched), utc_datetime or "
            "utc_timestamp (any stamp-like value), or parse_iso_utc. A site that REFUSES a "
            "naive value, or must return one, has a different contract: allowlist it with that"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_regex_finder(r"\btzinfo is (?:not )?None\b"),
        exempt=lambda rel: rel == "src/timefmt.py",
        allowed={
            "src/telemetry.py": (
                1,
                "TelemetryRecord.__post_init__ keeps its `is UTC` fast path inline: timefmt "
                "imports pandas and telemetry is a layer-0 module imported by pandas-free "
                "processes (importing it must not load pandas)",
            ),
            "scripts/tag.py": (
                3,
                "naive-is-UTC on ISO text, the assume_utc rule; the CLI imports no pandas and "
                "timefmt does, and a tag is stamped in the operator's seconds, not a hot path",
            ),
            "src/analysis/cold_start_inventory.py": (
                1,
                "a pandas stamp localized to UTC but an aware non-UTC value kept as it is "
                "(`.to_pydatetime()`); utc_datetime would convert it and floor to microseconds",
            ),
            "src/analysis/workbench.py": (
                1,
                "localizes a naive pandas stamp and keeps an aware one's own offset, and the "
                "`flashed_at` text it writes carries that offset; utc_timestamp would convert",
            ),
            "src/analysis/dyno_inputs.py": (
                1,
                "refuses a naive window bound (`invalid_input`); it does not coerce one",
            ),
            "src/control/brain_reads.py": (
                1,
                "refuses a naive time with a 400 `bad_time`; it does not coerce one",
            ),
            "src/control/updater.py": (
                1,
                "a naive stamp is not an instant here: `parse_iso` answers None for it",
            ),
            "src/evidence/ledger.py": (
                1,
                "a validator that refuses a naive query bound",
            ),
            "src/evidence/records.py": (
                1,
                "a validator that refuses a naive record time",
            ),
            "src/models/change_detection.py": (
                1,
                "a validator that refuses a naive reference time",
            ),
            "src/storage/telemetry_query.py": (
                1,
                "the opposite contract: a bound is returned as NAIVE UTC so it compares against "
                "the naive session-id parse",
            ),
            "tools/import_uprev_log.py": (
                1,
                "refuses a naive --started-at (guessing its zone would shift the session clock)",
            ),
            "tools/memory.py": (
                1,
                "refuses a naive instant on the command line; it does not coerce one",
            ),
        },
        bad=(
            "def _aware(moment):\n"
            "    if moment.tzinfo is None:\n"
            "        return moment.replace(tzinfo=UTC)\n"
            "    return moment\n"
        ),
        good=(
            "from src.timefmt import assume_utc\n"
            "moment = assume_utc(moment)\n"
            "tz = moment.tzinfo  # reading the zone is not coercing it\n"
        ),
    ),
    Rule(
        name="hand-written-previous-read-lookup",
        why=(
            '`searchsorted(times, at, side="right") - 1` is the latest read at or before an '
            "instant, and R11 made src.signals.time_lookup.previous_sample_indices the one place "
            "that answers it, with its age bound and its NaN, infinity and equal-stamp rules "
            "(R24.7: fuel_comp_inputs, BaroSamples.as_of, delivery_evidence and analog_pulsation "
            "each still carried their own). Call previous_sample_indices (or "
            "bracketing_sample_indices for the read on each side), or src.signals.series for a "
            "window or a held state. A bin or breakpoint lookup is a different question "
            "(src.signals.bins) and a first argument named `edges` is not flagged"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_regex_finder(r"searchsorted\((?!edges\b).*side=[\"']right[\"']\)\)?\s*-\s*1"),
        exempt=lambda rel: rel in ("src/signals/time_lookup.py", "src/signals/series.py"),
        allowed={
            "src/analysis/fuel_plant_eval.py": (
                1,
                "`_last_event_before`: seconds since the latest event, sorted here; it differs "
                "from time_lookup on a NaN instant (NaN age, not inf), so it is left",
            ),
            "src/analysis/fuel_comp_samples.py": (
                2,
                "`_seconds_since` (the same seconds-since-the-latest-cut arithmetic) and the "
                "first read at or before a hull's start in the delay-bracket walk; age and "
                "hull arithmetic on a pre-sorted series. Not migrated in R24.7, which named "
                "the value lookups",
            ),
            "src/analysis/fuel_comp_restore.py": (
                1,
                "`_bracket` is at-or-AFTER on purpose (a byte read on an rpm read is bracketed "
                "by that read twice); its docstring says why (R24.7)",
            ),
            "src/analysis/behavior_validation_inputs.py": (
                1,
                "the resampler grid row of a read's second (a floor plus a 1 us nudge), not a "
                "bounded read lookup",
            ),
            "src/analysis/lambda_delivery.py": (
                1,
                "the first read at or before `time - dwell` in a steady-dwell walk; not "
                "reviewed in R24.7",
            ),
            "scripts/lambda_delivery_evidence.py": (
                2,
                "previous rpm and previous state read per time; a script copy of "
                "lambda_delivery, not reviewed in R24.7",
            ),
            "src/analysis/compare.py": (
                1,
                "the age of the held read behind each reference read pairing refused: an account "
                "of the pairing, not a contextual lookup; not reviewed in R24.7",
            ),
            "src/analysis/pulls.py": (
                1,
                "a held series sampled on a grid, the index clipped to the first read: a "
                "resample with no age bound",
            ),
            "src/plausibility/offline.py": (
                2,
                "the mode-label grid row in force at each sample (the grid is the time base): "
                "a hold with no age bound",
            ),
            "src/analysis/engine_dynamics.py": (
                2,
                "`hold_on_grid` and `hold_gap_on_grid`: a read held across a grid with no age "
                "bound, the gap it is held across reported beside it",
            ),
            "src/signals/afr/flash_history.py": (
                1,
                "the revision in force at a time, clipped to the first: a registry lookup "
                "with no age bound",
            ),
            "src/vehicle/tune_revisions.py": (
                1,
                "the revision in force at each instant: a registry lookup with no age bound",
            ),
        },
        bad='index = np.searchsorted(times, at, side="right") - 1\n',
        good=(
            "index = previous_sample_indices(times, at, max_age_s=2.0)\n"
            'slot = np.searchsorted(edges, rpm, side="right") - 1\n'
        ),
    ),
    Rule(
        name="stdlib-urlopen-outside-daemon-http",
        why=(
            "three stdlib HTTP clients (canaryctl, passive_client, three sites in canary_desk) "
            "each built their own Request and Authorization header, and two token resolvers "
            "disagreed about CANARY_CONTROL_TOKEN_FILE (R30.13). Open the daemon with "
            "src.control.daemon_http.open_url (token via resolve_token, URL via base_url)"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_regex_finder(r"\burlopen\("),
        exempt=lambda rel: rel == "src/control/daemon_http.py",
        allowed={
            "scripts/canaryctl.py": (
                2,
                "stdlib-only on purpose: docs/truck-test.md tells the operator to scp this one "
                "file to a laptop with no checkout, so it imports nothing from src; "
                "tests/test_daemon_http_token.py pins its token and base-URL rules to "
                "daemon_http's",
            ),
        },
        bad="with urlopen(req, timeout=5) as r:\n    pass\nurllib.request.urlopen(url)\n",
        good="with open_url(url, timeout=5) as r:\n    pass\n",
    ),
    Rule(
        name="kit-type-restates-twin-kit",
        why=(
            "the simulator's kit is the runner's kit plus a contract: `SimKit(TwinKit)` (R25.4). "
            "Two classes holding the same eight fields needed a `RunnerKit` protocol to bridge "
            "them, and a field added to one was missing from the other. Derive from "
            "twin_runner.TwinKit instead of restating its fields"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_restated_kit_type,
        exempt=lambda rel: rel == "src/analysis/twin_runner.py",
        allowed={},
        bad=(
            "class MyKit:\n"
            "    model_sha256: str\n"
            "    rom_map: object\n"
            "    twin: object\n"
            "    viewer: object\n"
            "    plant: object\n"
            "    delay: object\n"
        ),
        good=(
            "class SimKit(TwinKit):\n"
            "    contract: object\n"
            "class Other:\n"
            "    plant: object\n"
            "    delay: object\n"
            "    viewer: object\n"
        ),
    ),
    Rule(
        name="kit-loader-copies",
        why=(
            "`paired_scenarios.load_kit(profile_dir, *, plant_version=None)` is the one kit "
            "loader (R25.4): `engine_dynamics.load_kit` (a different 3-tuple) shared its name and "
            "`load_sim_kit` loaded the plant, then loaded it again. A new `load_<x>_kit` is "
            "another path that parses the profile's files; take `plant_version=` on load_kit, "
            "or list the new loader here with what it returns that load_kit does not"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_kit_loader,
        allowed={
            "src/analysis/paired_scenarios.py": (
                1,
                "load_kit: the simulator's kit (TwinKit plus the contract)",
            ),
            "src/analysis/twin_runner.py": (
                1,
                "load_twin_kit: the runner's kit, whose plant version is required and never "
                "defaulted (E07.3's pins are fuel-mv-1, the simulator's is sim_kit.yaml's)",
            ),
            "src/analysis/sim_montecarlo.py": (
                1,
                "load_sim_kit: load_kit on the plant sim_kit.yaml declares, with that plant's "
                "uncertainty declaration checked against it",
            ),
            "src/analysis/engine_dynamics.py": (
                1,
                "load_manifold_kit: the contract, manifold plant and fuel plant the manifold "
                "checks read; not a simulator kit (renamed from load_kit, R25.4)",
            ),
        },
        bad="def load_kit(profile_dir):\n    return profile_dir\n",
        good="def load_manifold_checks(profile_dir):\n    return profile_dir\nkit = load_kit(p)\n",
    ),
    Rule(
        name="uncached-yaml-model-load-in-analysis",
        why=(
            "`Model.model_validate(load_yaml(path.read_bytes()))` re-parses its file on every "
            "call: ecu_application_model.yaml (~30 ms) was read independently by six callers "
            "per request (R25.4). Read a profile file through src.yaml_load.load_yaml_model "
            "(cached by the file's identity, the error names the file, sha256 over the raw "
            "bytes), and treat the instance as read-only. The other sites migrate when their "
            "file is next touched (R24.3)"
        ),
        roots=("src/analysis",),
        suffixes=(".py",),
        find=_located(
            re.compile(r"\.model_validate\(\s*(?:load_yaml|_parsed)\("),
            "model_validate(load_yaml(...))",
        ),
        allowed={
            **_grant(
                "R24.3: not yet moved to load_yaml_model (not on the simulator's kit path)",
                {
                    "src/analysis/behavior_validation_schema.py": 1,
                    "src/analysis/fuel_comp_inputs.py": 1,
                    "src/analysis/fuel_plant.py": 1,
                    "src/analysis/known_cases.py": 1,
                    "src/analysis/lambda_delivery.py": 1,
                    "src/analysis/memory_verification.py": 1,
                    "src/analysis/noise_floor.py": 2,
                    "src/analysis/operating_context.py": 1,
                    "src/analysis/rom_editor.py": 1,
                    "src/analysis/rom_targets.py": 1,
                    "src/analysis/torque_plant.py": 1,
                    "src/analysis/tuning_frame.py": 1,
                },
            ),
        },
        bad="model = Profile.model_validate(load_yaml(path.read_bytes()))\n",
        good=(
            "model = load_yaml_model(path, Profile).model\n"
            "bad = load_yaml(text)  # a parse alone is not a model load\n"
        ),
    ),
    Rule(
        name="operating-point-type-copies",
        why=(
            "there are three operating-point types, each with one job (R25.8): "
            "sim_design.DesignPoint (the stored, hashed design), "
            "paired_scenarios.OperatingPoint (what a paired run takes) and "
            "sim_montecarlo.McPoint (a design point with its fill-byte interval). The Monte "
            "Carlo one was also called DesignPoint, and an import of either read as the other. "
            "Do not define a class of one of these names anywhere but its home"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_operating_point_type_elsewhere,
        allowed={},
        bad="class DesignPoint:\n    rpm: float\n",
        good="class GridPoint:\n    rpm: float\nclass McPointFixture:\n    rpm: float\n",
    ),
    Rule(
        name="point-source-literal-restated",
        why=(
            "the MAP, rail and battery source labels are declared once, as paired_scenarios."
            "MapSource, RailSource, BatterySource and GridRailSource (R25.8); sim_design "
            "declared them again in a different order and sim_montecarlo twice more as identity "
            "dicts whose only job was to narrow a str. Import the alias (typing.get_args "
            "lists its members)"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_point_source_literal,
        exempt=lambda rel: rel == "src/analysis/paired_scenarios.py",
        allowed={},
        bad='rail: Literal["measured", "working_assumption", "stated"]\n',
        good=(
            "rail: RailSource\n"
            'origin: Literal["working_assumption", "baseline_interval"]\n'
            'one: Literal["stated"]\n'
        ),
    ),
    Rule(
        name="fill-byte-literal",
        why=(
            "the contract quantity every steady point must state is "
            "paired_steady.FILL_BYTE (R25.8): it was a constant in one module, an alias in two "
            "and a bare literal in two more. Import it. A `Literal[...]` type cannot name a "
            "constant, so the one that lists the coordinates keeps the text "
            "(tests/test_paired_vocabulary.py pins that they agree)"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_regex_finder(r"""["']fuel_comp_load_byte["']"""),
        exempt=lambda rel: rel == "src/analysis/paired_steady.py",
        allowed={
            "src/analysis/sim_cells.py": (
                1,
                "`Coordinate = Literal[...]`: a type, which cannot name FILL_BYTE",
            ),
        },
        bad='conditioned = {"fuel_comp_load_byte": 60.0}\n',
        good="conditioned = {FILL_BYTE: 60.0}\nnote = 'fuel_comp_load_byte_x'\n",
    ),
    Rule(
        name="lumped-scale-literal",
        why=(
            "the fuel plant's lumped identified scale is fuel_plant.LUMPED_SCALE (R25.8): the "
            'name `"stoich_air_per_open_ms"` was a literal in three files and a constant in a '
            "fourth, so renaming the parameter would have missed a copy. Import the constant"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_regex_finder(r"""["']stoich_air_per_open_ms["']"""),
        exempt=lambda rel: rel == "src/analysis/fuel_plant.py",
        allowed={},
        bad='scale = baseline.values["stoich_air_per_open_ms"]\n',
        good="scale = baseline.values[LUMPED_SCALE]\n",
    ),
    Rule(
        name="phi-q14-literal",
        why=(
            "the Q14 scale of an equivalence ratio is injector_pulse.PHI_Q14 (R25.8); "
            "fuel_plant_eval multiplied by a literal 16384 beside it. Import the constant"
        ),
        roots=("src/analysis",),
        suffixes=(".py",),
        find=_regex_finder(r"\b16384\b"),
        exempt=lambda rel: rel == "src/analysis/injector_pulse.py",
        allowed={},
        bad='phi_q14 = frame["reference_phi"] * 16384\n',
        good='phi_q14 = frame["reference_phi"] * PHI_Q14\n',
    ),
    Rule(
        name="nearest-breakpoint-derived",
        why=(
            'the nearest breakpoint, "an exact half goes to the lower one", is '
            "src.decode.ecm_lookup.AxisHit.nearest / nearest_breakpoint (R25.10): it was derived "
            "three times (sim_cells.nearest_index on integers, rom_trace.nearest_cell_index on a "
            "float position, rom_trace.nearest_index), one name with two signatures. Take the "
            "hit's .nearest, or call nearest_breakpoint(breakpoints, value); a copy of the tie "
            "rule is a copy that can disagree about a cell"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_nearest_breakpoint_derived,
        exempt=lambda rel: rel == "src/decode/ecm_lookup.py",
        allowed={},
        bad=(
            "def nearest_index(hit):\n"
            "    return hit.index + 1 if 2 * hit.numerator > hit.span else hit.index\n"
        ),
        good=(
            "from src.decode.ecm_lookup import nearest_breakpoint\n"
            "cell = hit.nearest\n"
            "weight = float(hit.numerator) / float(hit.span)\n"
        ),
    ),
    Rule(
        name="git-subprocess-by-hand",
        why=(
            "run git through src.git_output.git_output / run_git (R25.11): five modules each "
            "wrote their own subprocess wrapper with its own timeout and its own idea of a "
            "failure (None, raise, exit code), and two scripts a sixth and seventh. Pass the "
            "repo as `repo=`, the timeout as `timeout=`, and `check=True` to raise GitError "
            "instead of getting None; `text=False` returns bytes for a caller that hashes them"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_git_subprocess,
        exempt=lambda rel: rel == "src/git_output.py",
        allowed={},
        bad='out = subprocess.run(["git", "-C", str(repo), "log"], capture_output=True)\n',
        good=(
            "from src.git_output import git_output\n"
            'out = git_output("log", repo=repo, timeout=10)\n'
        ),
    ),
    Rule(
        name="range-validator-copied",
        why=(
            "a raw count's range check is src.decode.ecm_lookup.require_byte / require_word / "
            "require_whole (R25.11): nissan_1zs44a_state_models, fuel_comp_load and air_charge "
            "each carried their own _byte/_word/_whole and BYTE_MAX/WORD_MAX, and the messages "
            "drifted. Call the shared one; a message a test pins is its `within` wording"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_range_validator_copy,
        exempt=lambda rel: rel == "src/decode/ecm_lookup.py",
        allowed=_grant(
            "a fourth copy, found by this rule's first run: a non-negative whole count with an "
            "optional maximum and the wording of a 16-bit or 32-bit flag word; not folded because "
            "`require_whole` has no unbounded form and a bound added to `bfs` would change what "
            "it accepts",
            {"src/decode/target_phi_command.py": 1},
        ),
        bad="def _byte(name, value):\n    return value\n",
        good="from src.decode.ecm_lookup import require_byte\nrequire_byte('x', 3)\n",
    ),
    Rule(
        name="evidence-built-by-hand",
        why=(
            "a tool that mints evidence goes through src.evidence.envelope.EvidenceEnvelope "
            "(R25.5): six modules each assembled the vehicle, provenance, one source whose "
            "window was also the validity, the quality block, the label merge and the append, "
            "and disagreed on details nobody chose (a window read three times, a refusal built "
            "as a second record). Build the envelope and call record() / unevaluable(); a "
            "record whose header differs takes dataclasses.replace(envelope, ...)"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_evidence_built_by_hand,
        exempt=lambda rel: rel.startswith("src/evidence/"),
        allowed={},
        bad=(
            "from src.evidence.records import Evidence\n"
            "record = Evidence(vehicle=v, provenance=p, conditions=c)\n"
        ),
        good=(
            "from src.evidence.envelope import EvidenceEnvelope\n"
            "from src.evidence.records import Evidence\n"
            "assert isinstance(record, Evidence)\n"
            "envelope.record(result)\n"
        ),
    ),
    Rule(
        name="session-window-reread",
        why=(
            "the window a stored session spans (the footers' first and last timestamp, else the "
            "start its name carries) is src.evidence.envelope.session_window (R25.5): delivery, "
            "comparison and twin evidence each read it, with three error messages and one copy "
            "that skipped the UTC normalisation. Call it instead of reading the footer and the "
            "name together"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_session_window_reread,
        exempt=lambda rel: rel == "src/evidence/envelope.py",
        allowed={},
        bad=(
            "def _window(session):\n"
            "    span = session_footer_span(session)\n"
            "    return span.first or session_started_at(session.name)\n"
        ),
        good=(
            "from src.evidence.envelope import session_window\n"
            "def _window(session):\n"
            "    return session_window(session)\n"
        ),
    ),
    Rule(
        name="observer-cost-by-hand",
        why=(
            "a live observer's last and worst tick is src.daemon.live_observer.TickCost (R29.11): "
            "plausibility, lambda delivery, the twin and the proposals each kept their own "
            "_last_tick_ms / _max_tick_ms pair with their own rounding. Hold a TickCost and read "
            "cost.last_ms / cost.max_ms where the block is composed"
        ),
        roots=("src/daemon",),
        suffixes=(".py",),
        find=_regex_finder(r"\b_(last|max)_tick_(ms|seconds)\b"),
        allowed={},
        bad="self._last_tick_ms = (time.perf_counter() - started) * 1000.0\n",
        good="seconds = self.cost.record(time.perf_counter() - started)\n",
    ),
    Rule(
        name="recorder-block-setter",
        why=(
            "a live observer publishes its /status block with "
            "InferenceTimingRecorder.set_block(name, mapping) (R29.11); the five set_<block> "
            "setters were one mailbox each, and a sixth would be another copy. Add the name to "
            "LIVE_BLOCKS instead"
        ),
        roots=("src", "tests", "tools", "scripts"),
        suffixes=(".py",),
        find=_regex_finder(
            r"\bdef set_(plausibility|committees|lambda_delivery|twin|proposals)\b"
            r"|\.set_(plausibility|committees|lambda_delivery|twin|proposals)\("
        ),
        exempt=lambda rel: rel == "tests/test_source_rules.py",
        allowed={},
        bad='recorder.set_twin({"enabled": False})\n',
        good='recorder.set_block("twin", {"enabled": False})\n',
    ),
    Rule(
        name="drain-started-by-hand",
        why=(
            "the record pipeline is started by src.daemon.pipeline.start_pipeline (R29.12): "
            "run_daemon and the validation harness each wired drain_queue_with_broadcast, and the "
            "harness once validated a drain with no GPS sink and no storage warning (R04.13). Call "
            "start_pipeline, or DrainWiring.drain for a drain started on its own"
        ),
        roots=("src", "tools", "scripts"),
        suffixes=(".py",),
        find=_regex_finder(r"\bdrain_queue_with_broadcast\("),
        exempt=lambda rel: rel in {"src/daemon/pipeline.py", "src/daemon/drain.py"},
        allowed={},
        bad="task = asyncio.create_task(drain_queue_with_broadcast(queue, writer, stop))\n",
        good="started = start_pipeline(components, config, queue=queue, writer=w, stop_event=e)\n",
    ),
    Rule(
        name="behavior-models-if-exists",
        why=(
            "an absent behavior artifact loads as None through "
            "src.behavior.behavior_models.load_behavior_models_if_present (R27.8): the "
            "conditional `load_behavior_models(p) if p.exists() else None` was written eleven "
            "times across src/, tools/ and scripts/. Call the helper"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_behavior_models_if_exists,
        exempt=lambda rel: rel == "src/behavior/behavior_models.py",
        allowed=_grant(
            "the daemon's model load; src/daemon/ was held by the concurrent R29.11/R29.12 "
            "composition work when R27.8 migrated the other ten",
            {"src/daemon/inference.py": 1},
        ),
        bad="models = load_behavior_models(path) if path.exists() else None\n",
        good="models = load_behavior_models_if_present(path)\n",
    ),
    Rule(
        name="reserved-log-key",
        why=(
            "logging raises KeyError when extra= names an attribute every record has "
            '(name, module, args, ...), and only once that level is on: "module" in the K-line '
            "session line passed every test and ended the daemon on its first ABS session on the "
            "truck (2026-12-27). Give the key a prefix, such as kline_module"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_reserved_log_key,
        allowed={},
        bad='log.info("started", extra={"module": label})\n',
        good='log.info("started", extra={"kline_module": label})\n',
    ),
    Rule(
        name="local-strict-base",
        why=(
            "schemas that refuse unknown keys derive from src.strict_model.StrictModel or "
            'FrozenStrictModel (R24.2): `class _Strict(BaseModel)` with extra="forbid" was '
            "written 51 times, each copy free to drift in frozen / populate_by_name / "
            "protected_namespaces. A further key goes in the subclass's own model_config "
            "(pydantic merges it over the base's); a helper goes in a subclass of the shared base"
        ),
        roots=("src",),
        suffixes=(".py",),
        find=_local_strict_base,
        exempt=lambda rel: rel == "src/strict_model.py",
        allowed={
            "src/analysis/llm_assist/cards.py": (
                1,
                "`_Strict(StrictModel)` adds the one `to_dict` every card shares",
            ),
            "src/analysis/rom_targets.py": (
                1,
                "`Strict(StrictModel)` adds strict=True (no coercion): the ROM target files "
                "rely on it and no other schema should inherit it",
            ),
        },
        bad='class _Strict(BaseModel):\n    model_config = ConfigDict(extra="forbid")\n',
        good="class Thing(StrictModel):\n    name: str\n",
    ),
    Rule(
        name="capture-store-built-by-hand",
        why=(
            "the daemon runs one CaptureProfileStore and one CaptureAutostart (R29.16): "
            "run_daemon, default_collectors, the validation harness and create_app each spelled "
            "the store's arguments out, the copies disagreed on custom PIDs and the K-line "
            "catalog, and create_app built a second store and autostart whenever it was not "
            "handed the daemon's. Build them with CaptureProfileStore.for_config(config) and "
            "CaptureAutostart.standard(session, live_source, replay_getter), and hand the "
            "daemon's to whatever reads them"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_regex_finder(r"\b(?:CaptureProfileStore|CaptureAutostart)\("),
        exempt=lambda rel: (
            rel in {"src/collection/capture_profiles.py", "src/control/profile_capture.py"}
        ),
        allowed={},
        bad="store = CaptureProfileStore(sources, config.collection, models_path)\n",
        good="store = CaptureProfileStore.for_config(config)\n",
    ),
    Rule(
        name="ecm-link-taken-by-hand",
        why=(
            "the ECM answers one question at a time (R31): a claim made while a question was in "
            "flight lost its answer, and the channel was then not asked for 30 s (2026-12-29). "
            "Take a turn with tx_gate.take_turn(...), which waits for that question, and send "
            "through a tx_gate.Question or a CanObdClient(turn=...). Only the K-line collector "
            "claims, for itself and for another tester, because they are on the wire already"
        ),
        roots=("src", "scripts", "tools"),
        suffixes=(".py",),
        find=_ecm_link_by_hand,
        exempt=lambda rel: rel == "src/collection/tx_gate.py",
        allowed={
            "src/collection/kline_collector.py": (3, "the K-line reader's and a tester's claims"),
            "src/control/ecu_flash.py": (1, "the flash kernel's own link, inside the flash turn"),
            "src/control/ecu_flash_job.py": (2, "keeps the ECM for a repair, and ends that"),
            "src/control/unverified_write.py": (1, "keeps the ECM for a repair after a restart"),
            "src/collection/process_state.py": (1, "the reset between runs in one process"),
            "src/validation/harness.py": (1, "the reset between runs in one process"),
        },
        bad='tx_gate.claim_ecm_session("ram_tables", ttl_seconds=30.0)\n',
        good='with tx_gate.take_turn("ram_tables", why="x", expected_seconds=1) as turn: ...\n',
    ),
)


#: Each form the vehicle-default rule must catch, with a twin it must leave alone.
VEHICLE_DEFAULT_FORMS: tuple[tuple[str, str, str], ...] = (
    ("argparse literal", 'p.add_argument("--profile", default="nissan-xterra-2008")\n', "ok"),
    ("plain assignment", 'DEFAULT_PROFILE = "nissan-xterra-2008"\n', "ok"),
    ("annotated assignment", 'DEFAULT_PROFILE: str = "nissan-xterra-2008"\n', "ok"),
    ("function default", 'def run(profile="nissan-xterra-2008"): ...\n', "def run(profile): ...\n"),
    (
        "keyword-only default",
        'def run(*, profile="nissan-xterra-2008"): ...\n',
        "def run(*, profile): ...\n",
    ),
    (
        "dataclass field default",
        'class C:\n    profile: str = "nissan-xterra-2008"\n',
        "class C:\n    profile: str\n",
    ),
    (
        "set_defaults",
        'p.set_defaults(profile="nissan-xterra-2008")\n',
        "p.set_defaults(handler=run)\n",
    ),
    (
        "default through a module constant",
        'ROOT = Path.home() / "canary-data"\np.add_argument("--root", default=ROOT)\n',
        'p.add_argument("--root", default=None)\n',
    ),
    (
        "constant in a function default",
        'X = "nissan-xterra-2008"\ndef run(profile=X): ...\n',
        "X = 1\ndef run(profile=X): ...\n",
    ),
    (
        "platform id",
        'p.add_argument("--recipe", default=PLATFORMS_DIR / "nissan-xterra-n50" / "r.yaml")\n',
        'p.add_argument("--recipe", default=None)\n',
    ),
    ("home directory", 'p.add_argument("--root", default=Path("~/canary-data/x"))\n', "ok"),
)


@pytest.mark.parametrize(("form", "bad", "good"), VEHICLE_DEFAULT_FORMS, ids=lambda v: v[:30])
def test_the_vehicle_default_rule_catches_every_form(form: str, bad: str, good: str) -> None:
    assert _vehicle_default("tools/x.py", bad), f"{form}: missed"
    if good != "ok":
        assert not _vehicle_default("tools/x.py", good), f"{form}: its twin was flagged"
    # Names that merely mention a vehicle are not defaults.
    assert not _vehicle_default(
        "tools/x.py", '"""Run on nissan-xterra-2008."""\nMSG = "nissan-xterra-n50"\n'
    )


# --- machinery ------------------------------------------------------------


def _walk(root: Path, relative: str, suffixes: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    for directory, dirs, files in os.walk(root / relative):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        base = Path(directory).relative_to(root)
        found += [(base / f).as_posix() for f in sorted(files) if f.endswith(suffixes)]
    return found


def scan(rule: Rule, root: Path = REPO) -> dict[str, list[Hit]]:
    """Every hit of ``rule`` under ``root``, by repo-relative path."""
    hits: dict[str, list[Hit]] = {}
    for relative in rule.roots:
        for rel in _walk(root, relative, rule.suffixes):
            if rule.exempt(rel):
                continue
            found = rule.find(rel, (root / rel).read_text(encoding="utf-8", errors="replace"))
            if found:
                hits[rel] = found
    return hits


def verdict(rule: Rule, hits: Mapping[str, list[Hit]]) -> list[str]:
    """The ways ``hits`` break the ratchet, each naming the rule and the place."""
    problems: list[str] = []
    for rel, found in sorted(hits.items()):
        listed = rule.allowed.get(rel)
        where = ", ".join(f"{rel}:{line}" for line, _ in found)
        if listed is None:
            problems.append(f"[{rule.name}] {where}: {found[0][1]} -- {rule.why}")
        elif len(found) > listed[0]:
            problems.append(
                f"[{rule.name}] {rel} has {len(found)} hits, {listed[0]} allowed "
                f"({listed[1]}); new one among {where} -- {rule.why}"
            )
        elif len(found) < listed[0]:
            problems.append(
                f"[{rule.name}] {rel} is down to {len(found)} hits: lower its allowlist "
                f"count from {listed[0]} to {len(found)}"
            )
    for rel in sorted(set(rule.allowed) - set(hits)):
        problems.append(
            f"[{rule.name}] {rel} no longer has the pattern: remove it from the allowlist"
        )
    return problems


@cache
def _scan_repo(name: str) -> dict[str, list[Hit]]:
    return scan(next(rule for rule in RULES if rule.name == name))


def _by_name() -> list[object]:
    return [pytest.param(rule, id=rule.name) for rule in RULES]


@pytest.mark.parametrize("rule", _by_name())
def test_the_allowlist_only_shrinks(rule: Rule) -> None:
    problems = verdict(rule, _scan_repo(rule.name))
    assert not problems, "\n  " + "\n  ".join(problems)


@pytest.mark.parametrize("rule", _by_name())
def test_the_predicate_flags_the_bad_snippet_and_not_the_good_one(rule: Rule) -> None:
    probe = f"{rule.roots[0]}/probe{rule.suffixes[0]}"
    assert rule.find(probe, rule.bad), f"{rule.name}: the predicate misses its own bad example"
    assert not rule.find(probe, rule.good), f"{rule.name}: the predicate flags its good example"


@pytest.mark.parametrize("rule", _by_name())
def test_a_violation_in_a_scanned_file_is_reported(rule: Rule, tmp_path: Path) -> None:
    target = tmp_path / rule.roots[0] / f"brand_new_violation{rule.suffixes[0]}"
    target.parent.mkdir(parents=True)
    target.write_text(rule.bad)
    hits = scan(rule, tmp_path)
    relative = target.relative_to(tmp_path).as_posix()
    assert relative in hits
    problems = verdict(rule, hits)
    assert any(relative in p and rule.name in p and rule.why in p for p in problems)


def test_the_ratchet_reports_growth_shrinkage_and_stale_entries() -> None:
    rule = Rule(
        name="probe",
        why="the incident",
        roots=("x",),
        suffixes=(".py",),
        find=_regex_finder("BAD"),
        allowed={"x/a.py": (1, "old"), "x/b.py": (2, "old"), "x/gone.py": (1, "old")},
    )
    hits = {"x/a.py": [(3, "BAD"), (9, "BAD")], "x/b.py": [(1, "BAD")], "x/new.py": [(2, "BAD")]}
    problems = verdict(rule, hits)
    assert len(problems) == 4
    assert any("x/a.py has 2 hits, 1 allowed" in p and "the incident" in p for p in problems)
    assert any("x/b.py is down to 1" in p and "from 2 to 1" in p for p in problems)
    assert any("x/new.py:2" in p and "the incident" in p for p in problems)
    assert any("x/gone.py no longer has the pattern: remove it" in p for p in problems)
    assert (
        verdict(
            rule,
            {"x/a.py": [(1, "BAD")], "x/b.py": [(1, "BAD"), (2, "BAD")], "x/gone.py": [(1, "BAD")]},
        )
        == []
    )


@pytest.mark.parametrize(
    "by_hand",
    [
        "tx_gate.claim_ecm_session('ram_tables')\n",
        "from src.collection.tx_gate import claim_ecm_session\n",
        "from src.collection.tx_gate import claim_ecm_session as c\n",
        "from src.collection import tx_gate as g\ng.release_ecm_session('kline')\n",
        "tx_gate.reset_ecm_session_claims()\n",
        "tx_gate.keep_for_repair()\n",
        "tx_gate.end_repair()\n",
        "tx_gate._claims.clear()\n",
        "from src.collection import tx_gate as g\ng._claim('ram_tables')\n",
        "import src.collection.tx_gate as g\ng._claims.clear()\n",
        "from src.collection.tx_gate import _claim\n",
        "from src.collection.tx_gate import _claims as c\n",
        "getattr(tx_gate, name)('ram_tables')\n",
        "self._bus.send(message)\n",
        "bus.send(message)\n",
        "b = self._bus\nb.send(message)\n",
        "self.link = bus\nself.link.send(message)\n",
        "def go(b: can.BusABC) -> None:\n    b.send(message)\n",
        "with bus_factory(config) as b:\n    b.send(message)\n",
        "bus_factory(config).send(message)\n",
        "can.Bus(channel='can0').send(message)\n",
        "getattr(bus, 'send')(message)\n",
        "anything.send_periodic(message, 0.01)\n",
    ],
)
def test_the_ecm_link_rule_catches_these_forms(by_hand: str) -> None:
    assert _ecm_link_by_hand("src/x.py", by_hand)


@pytest.mark.parametrize(
    "fine",
    [
        "question.send(message)  # not bus.send\n",
        "from src.collection import tx_gate as g\ng.take_turn('ram_tables')\n",
        "from src.collection.tx_gate import take_turn\n",
        "self._claim('read')\n",
        "b = socket()\nb.send(data)\n",
        "client = CanObdClient(bus)\nclient.send(data)\n",
    ],
)
def test_the_ecm_link_rule_leaves_these_alone(fine: str) -> None:
    assert not _ecm_link_by_hand("src/x.py", fine)


def test_every_rule_has_a_unique_name_and_a_reason() -> None:
    names = [rule.name for rule in RULES]
    assert len(names) == len(set(names))
    assert all(rule.why and rule.bad and rule.good for rule in RULES)
    assert all(reason for rule in RULES for _, reason in rule.allowed.values())


def test_the_scan_is_by_file_and_skips_vendored_trees(tmp_path: Path) -> None:
    for sub in ("src/a", "src/node_modules/b", "src/dist", "src/.venv/c"):
        (tmp_path / sub).mkdir(parents=True)
        (tmp_path / sub / "m.py").write_text("x = 1\n")
    assert _walk(tmp_path, "src", (".py",)) == ["src/a/m.py"]


def _outside_mypy_scope(
    mypy_config: Mapping[str, Any], root: Path, trees: tuple[str, ...]
) -> list[str]:
    """Python files under ``trees`` that bare ``mypy`` would never load (R30.6).

    ``[tool.mypy] files`` names directories; mypy loads everything beneath them
    except what ``exclude`` removes. So a file is out of scope when no entry of
    ``files`` is a directory above it, or when ``exclude`` is set at all (an
    exclusion list is the quiet way a script drops back out).
    """
    if mypy_config.get("exclude"):
        return [f"[tool.mypy] exclude = {mypy_config['exclude']!r}"]
    raw = mypy_config.get("files", [])
    entries = [str(raw)] if isinstance(raw, str) else [str(e) for e in raw]
    roots = tuple(e.rstrip("/") + "/" for e in entries)
    return [
        rel for tree in trees for rel in _walk(root, tree, (".py",)) if not rel.startswith(roots)
    ]


def test_every_script_and_tool_is_type_checked() -> None:
    """R30.6: mypy once loaded only ``src`` and ``tests``, so 31 scripts (among them
    ``check_dev_env.py``, which gates every push) were never checked unless a test
    happened to import them. Add the directory to ``[tool.mypy] files`` instead of
    leaving a script out; ``namespace_packages`` / ``explicit_package_bases`` are
    what let a directory with no ``__init__.py`` load under its own name.
    """
    config = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["mypy"]
    assert not _outside_mypy_scope(config, REPO, ("scripts", "tools"))
    assert config.get("namespace_packages") is True
    assert config.get("explicit_package_bases") is True


def test_the_mypy_scope_check_names_a_file_it_would_miss(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "a.py").write_text("x = 1\n")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "b.py").write_text("x = 1\n")
    trees = ("scripts", "tools")
    assert _outside_mypy_scope({"files": ["src", "scripts"]}, tmp_path, trees) == ["tools/b.py"]
    assert _outside_mypy_scope({"files": "scripts"}, tmp_path, trees) == ["tools/b.py"]
    assert _outside_mypy_scope({"files": ["scripts", "tools"]}, tmp_path, trees) == []
    assert _outside_mypy_scope({"files": ["scripts", "tools"], "exclude": "b"}, tmp_path, trees)
