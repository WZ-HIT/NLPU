"""Capability-isolated dual-parser specification & modeling package for v5.3.2 (`{A, B, C, D}`).

Supports switching `PARSER_PROFILE` via read-only container config `_profile_config.py` (or env `V532_PARSER_PROFILE`):
- `"v2.1"` (Arms `A`, `B`): delegates `model_tests` directly to frozen `public_v53.test_modeler.model_tests_for_contract`
  while preserving identical contract DSL, obligation matrix, identity resolver, and 6-type `UNKNOWN_*` schema.
- `"v2.2"` (Arms `C`, `D`): runs enhanced cross-file `test_modeler_v22.model_tests_for_contract_v22`
  (import-alias resolution, cross-file 1-hop helper return provenance, `pytest` fixture return/yield tracking,
  inherited class/setUp `self.<attr>` & MRO signature resolution, constant/`@parametrize` propagation,
  and derived `result.attr` provenance separation).
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_BATCH_DIR = _THIS_DIR.parent
if "public_v53" not in sys.modules:
    if (_BATCH_DIR / "public_v53" / "__init__.py").is_file():
        if str(_BATCH_DIR) not in sys.path:
            sys.path.insert(0, str(_BATCH_DIR))
    elif Path("/run/v53-spec-v21/__init__.py").is_file():
        import importlib.util

        _sp = importlib.util.spec_from_file_location(
            "public_v53",
            "/run/v53-spec-v21/__init__.py",
            submodule_search_locations=["/run/v53-spec-v21"],
        )
        if _sp and _sp.loader:
            _m = importlib.util.module_from_spec(_sp)
            sys.modules["public_v53"] = _m
            _sp.loader.exec_module(_m)


def resolve_parser_profile(override: str | None = None) -> str:
    if override in {"v2.1", "v2.2"}:
        return override
    cfg_p = _THIS_DIR / "_profile_config.py"
    if cfg_p.is_file():
        ns: dict[str, Any] = {}
        try:
            exec(compile(cfg_p.read_text(encoding="utf-8"), str(cfg_p), "exec"), ns)
            val = str(ns.get("PARSER_PROFILE") or "").strip()
            if val in {"v2.1", "v2.2"}:
                return val
        except Exception:
            pass
    env_val = str(os.environ.get("V532_PARSER_PROFILE") or "").strip()
    if env_val in {"v2.1", "v2.2"}:
        return env_val
    return "v2.2"


def spec_engine_version(profile: str | None = None) -> str:
    p = resolve_parser_profile(profile)
    return f"public-v532-spec-p_{p}"


SPEC_ENGINE_VERSION = spec_engine_version()

from public_v53.contracts import (  # type: ignore
    ALLOWED_FORMALIZABILITY_TIERS,
    ALLOWED_SOURCE_KINDS,
    CONTRACT_SCHEMA_VERSION,
    validate_contract_document,
)
from public_v53.identity import (  # type: ignore
    apply_delta_to_p0,
    resolve_test_identities,
)
from public_v53.obligations import (  # type: ignore
    ALLOWED_CLAUSE_TERMINAL_STATES,
    ALLOWED_EXTENSION_STATES,
    ALLOWED_IMPACT_STATES,
    MAX_SEARCH_ITERATIONS,
    OBLIGATION_SCHEMA_VERSION,
    compute_joint_update_decision,
    init_obligation_matrix,
    summarize_obligation_matrix,
    update_obligation_matrix,
)

from .unknown_taxonomy import (
    ALLOWED_UNKNOWN_TYPES,
    UNKNOWN_NEXT_ACTIONS,
    annotate_pair_result_unknown_type,
    classify_pair_unknown_type,
    summarize_unknown_types,
)
from .test_modeler_v22 import (
    TEST_MODEL_V22_SCHEMA_VERSION,
    model_tests_for_contract_v22,
)


def model_tests_for_profile(
    *,
    repo_root: Path,
    raw_test_ids: list[str],
    contract_doc: dict[str, Any] | None = None,
    parser_profile: str | None = None,
) -> dict[str, Any]:
    prof = resolve_parser_profile(parser_profile)
    if prof == "v2.1":
        from public_v53.test_modeler import model_tests_for_contract  # type: ignore

        res = model_tests_for_contract(
            repo_root=repo_root,
            raw_test_ids=raw_test_ids,
            contract_doc=contract_doc,
        )
        res = dict(res)
        res["parser_profile"] = "v2.1"
        res["modeler_version"] = "public-v532-spec-p_v2.1"
        res["delegated_from"] = "public-v53-spec-v2.1"
        return res
    return model_tests_for_contract_v22(
        repo_root=repo_root,
        raw_test_ids=raw_test_ids,
        contract_doc=contract_doc,
    )


__all__ = [
    "SPEC_ENGINE_VERSION",
    "TEST_MODEL_V22_SCHEMA_VERSION",
    "ALLOWED_UNKNOWN_TYPES",
    "UNKNOWN_NEXT_ACTIONS",
    "resolve_parser_profile",
    "spec_engine_version",
    "model_tests_for_profile",
    "model_tests_for_contract_v22",
    "classify_pair_unknown_type",
    "annotate_pair_result_unknown_type",
    "summarize_unknown_types",
    "validate_contract_document",
    "resolve_test_identities",
    "apply_delta_to_p0",
    "compute_joint_update_decision",
    "init_obligation_matrix",
    "update_obligation_matrix",
    "summarize_obligation_matrix",
]
