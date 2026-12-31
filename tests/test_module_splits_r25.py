"""The module splits of R25.6 and R25.9 and the shared helpers of R25.11, pinned.

A move changes no behaviour, so these are the claims a move can break: an old import path
still gives the same object (``is``), a moved name is not left behind as a second copy, and
the one module that could not keep its old names (a cycle) really did not.
"""

from __future__ import annotations

import ast
import importlib

import pytest

from src.analysis import (
    artifact_lineage,
    derived_definitions,
    lineage_recheck,
    plant_validation,
    plant_validation_ecu,
    plant_validation_schema,
    target_phi,
    target_phi_definition,
    target_phi_stream,
)
from src.decode import air_charge, ecm_lookup, fuel_comp_load
from src.paths import REPO_ROOT


@pytest.mark.parametrize(
    "name",
    [
        "DERIVED_MODULE_PATHS",
        "DerivedDefinitions",
        "derived_definitions_loader",
        "parse_derived_definitions",
        "parse_derived_sources",
    ],
)
def test_artifact_lineage_re_exports_the_derived_definitions_reader(name: str) -> None:
    assert getattr(artifact_lineage, name) is getattr(derived_definitions, name)


def test_the_derived_definitions_reader_does_not_depend_on_catalog_lineage() -> None:
    """The dependency runs one way, which is what lets ``artifact_lineage`` re-export it."""
    tree = ast.parse((REPO_ROOT / "src/analysis/derived_definitions.py").read_text())
    imported = {
        n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module is not None
    }
    assert "src.analysis.artifact_lineage" not in imported


@pytest.mark.parametrize("name", lineage_recheck.__all__)
def test_the_session_recheck_group_lives_in_lineage_recheck_only(name: str) -> None:
    """``lineage_recheck`` imports the catalog types from ``artifact_lineage``, so the old
    module cannot re-export it back (a cycle): a caller of the old path fails at once instead
    of getting a stale copy."""
    assert hasattr(lineage_recheck, name)
    assert not hasattr(artifact_lineage, name), f"artifact_lineage.{name} came back"


def test_the_names_lineage_recheck_borrows_are_public() -> None:
    for name in ("RAW_DID_RE", "did_label", "resolve_catalog_entry"):
        assert hasattr(artifact_lineage, name)
        assert not hasattr(artifact_lineage, f"_{name}"), f"_{name} is the old private name"


@pytest.mark.parametrize(
    "name", ["TWIN_FILE", "MapIdentity", "TwinDefinition", "load_twin_definition"]
)
def test_target_phi_re_exports_its_definition(name: str) -> None:
    assert getattr(target_phi, name) is getattr(target_phi_definition, name)


def test_the_definition_schema_is_defined_once() -> None:
    """No pydantic class of the definition is left in ``target_phi`` (it re-exports four names,
    and two helpers ``target_phi_stream`` and its tests use are public now)."""
    classes = [
        n.name
        for n in ast.parse((REPO_ROOT / "src/analysis/target_phi.py").read_text()).body
        if isinstance(n, ast.ClassDef)
    ]
    assert not [c for c in classes if c in vars(target_phi_definition) and c != "TwinDefinition"]
    assert "Series" in classes
    assert getattr(target_phi_stream, "Series") is target_phi.Series  # noqa: B009
    assert getattr(target_phi_stream, "assess") is target_phi.assess  # noqa: B009
    assert not hasattr(target_phi, "_Series") and not hasattr(target_phi, "_assess")


def test_the_range_validators_have_one_home() -> None:
    """A module may import ``BYTE_MAX`` / ``WORD_MAX`` (the same object); none defines its own
    or keeps a private ``_byte`` / ``_word`` / ``_whole``."""
    nissan_1zs44a_state_models = importlib.import_module("src.analysis.nissan_1zs44a_state_models")
    for module in (air_charge, fuel_comp_load, nissan_1zs44a_state_models):
        for name in ("_byte", "_word", "_whole"):
            assert not hasattr(module, name), f"{module.__name__}.{name}"
        for name in ("BYTE_MAX", "WORD_MAX"):
            if hasattr(module, name):
                assert getattr(module, name) is getattr(ecm_lookup, name), module.__name__
    assert (ecm_lookup.BYTE_MAX, ecm_lookup.WORD_MAX) == (255, 65535)


def test_the_shared_validators_keep_the_wording_their_callers_pin() -> None:
    with pytest.raises(ValueError, match="not a whole raw count"):
        ecm_lookup.require_byte("K", 1.5)
    with pytest.raises(ValueError, match="not a byte"):
        ecm_lookup.require_byte("K", 256)
    with pytest.raises(ValueError, match="outside"):
        ecm_lookup.require_word("K", 0x10000)
    with pytest.raises(ValueError, match="not a 16-bit word"):
        ecm_lookup.require_word("K", -1)
    assert ecm_lookup.require_byte("K", 255.0) == 255
    assert ecm_lookup.require_word("K", 65535) == 65535


# -- R25.6: plant_validation is three modules and one scoring rule -------------------------

#: Imports run down this list only: each may import the ones before it.
PLANT_VALIDATION = (plant_validation_schema, plant_validation, plant_validation_ecu)


def _tree(module: object) -> ast.Module:
    name = getattr(module, "__name__")  # noqa: B009
    return ast.parse((REPO_ROOT / f"{name.replace('.', '/')}.py").read_text())


def _defined(module: object) -> set[str]:
    out: set[str] = set()
    for n in _tree(module).body:
        if isinstance(n, ast.ClassDef | ast.FunctionDef):
            out.add(n.name)
        elif isinstance(n, ast.Assign | ast.AnnAssign):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            out.update(t.id for t in targets if isinstance(t, ast.Name))
    return out - {"__all__"}


def test_each_plant_validation_name_has_one_home_and_no_re_export() -> None:
    seen: set[str] = set()
    for module in PLANT_VALIDATION:
        defined = _defined(module)
        assert set(module.__all__) <= defined, f"{module.__name__} re-exports a name"
        assert not defined & seen, f"{module.__name__} defines a second copy"
        seen |= defined
    # What moved is gone from the old path, so a stale caller fails at once.
    for name in ("load_interventions", "resolve_boundary", "InterventionFile", "EcuAmendment"):
        assert not hasattr(plant_validation, name), f"plant_validation.{name} came back"
    for name in plant_validation_ecu.__all__:
        assert not hasattr(plant_validation, name), f"plant_validation.{name} came back"


def test_the_plant_validation_modules_import_one_way() -> None:
    for i, module in enumerate(PLANT_VALIDATION):
        imported: set[str] = set()
        for n in ast.walk(_tree(module)):
            if isinstance(n, ast.ImportFrom) and n.module:
                # ``from src.analysis import x`` names the module in the alias.
                imported |= {n.module, *(f"{n.module}.{a.name}" for a in n.names)}
            elif isinstance(n, ast.Import):
                imported |= {a.name for a in n.names}
        later = {m.__name__ for m in PLANT_VALIDATION[i:]}
        assert not imported & later, f"{module.__name__} imports {sorted(imported & later)}"


def test_both_verdicts_take_their_seal_from_one_mixin() -> None:
    sealed = plant_validation_schema.Sealed
    for cls in (plant_validation.InterventionVerdict, plant_validation_ecu.EcuOutputVerdict):
        assert issubclass(cls, sealed)
        assert not {"_digest", "_mint", "verify"} & set(vars(cls)), cls.__name__


def test_only_score_effect_reads_an_effect_tests_bounds() -> None:
    """The rule was written three times with two answers (no signed pair failed the lambda and
    trim tests and passed the ECU ones). A second reader of the bounds is a second rule."""
    bounds = {"direction_agreement", "within_uncertainty"}
    readers: set[str] = set()
    for path in sorted((REPO_ROOT / "src").rglob("*.py")):
        for top in ast.parse(path.read_text()).body:
            if any(isinstance(n, ast.Attribute) and n.attr in bounds for n in ast.walk(top)):
                readers.add(f"{path.name}:{getattr(top, 'name', top.lineno)}")
    assert readers == {"plant_validation.py:score_effect"}
