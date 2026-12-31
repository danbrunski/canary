"""The module splits of R25.9 and the shared helpers of R25.11 keep every public name.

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
