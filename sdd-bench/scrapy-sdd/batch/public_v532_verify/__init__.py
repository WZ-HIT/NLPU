"""Capability-isolated dual-parser machine verification package for v5.3.2 (`B` = `v2.1`, `D` = `v2.2`)."""
from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_BATCH_DIR = _THIS_DIR.parent


def _bootstrap_deps() -> None:
    if "public_v53" not in sys.modules:
        if (_BATCH_DIR / "public_v53" / "__init__.py").is_file():
            if str(_BATCH_DIR) not in sys.path:
                sys.path.insert(0, str(_BATCH_DIR))
        elif Path("/run/v53-spec-v21/__init__.py").is_file():
            import importlib.util

            sp = importlib.util.spec_from_file_location(
                "public_v53", "/run/v53-spec-v21/__init__.py", submodule_search_locations=["/run/v53-spec-v21"]
            )
            if sp and sp.loader:
                m = importlib.util.module_from_spec(sp)
                sys.modules["public_v53"] = m
                sp.loader.exec_module(m)
    if "public_v53_verify" not in sys.modules:
        if (_BATCH_DIR / "public_v53_verify" / "__init__.py").is_file():
            if str(_BATCH_DIR) not in sys.path:
                sys.path.insert(0, str(_BATCH_DIR))
        elif Path("/run/v53-verify-v21/__init__.py").is_file():
            import importlib.util

            sp = importlib.util.spec_from_file_location(
                "public_v53_verify", "/run/v53-verify-v21/__init__.py", submodule_search_locations=["/run/v53-verify-v21"]
            )
            if sp and sp.loader:
                m = importlib.util.module_from_spec(sp)
                sys.modules["public_v53_verify"] = m
                sp.loader.exec_module(m)
    if "public_v532" not in sys.modules:
        if (_BATCH_DIR / "public_v532" / "__init__.py").is_file():
            if str(_BATCH_DIR) not in sys.path:
                sys.path.insert(0, str(_BATCH_DIR))
        elif Path("/run/v53-spec/__init__.py").is_file():
            import importlib.util

            sp = importlib.util.spec_from_file_location(
                "public_v532", "/run/v53-spec/__init__.py", submodule_search_locations=["/run/v53-spec"]
            )
            if sp and sp.loader:
                m = importlib.util.module_from_spec(sp)
                sys.modules["public_v532"] = m
                sp.loader.exec_module(m)


_bootstrap_deps()

from public_v532 import resolve_parser_profile  # type: ignore
from public_v532.unknown_taxonomy import annotate_pair_result_unknown_type, summarize_unknown_types  # type: ignore
from .verifier_v22 import VERIFICATION_REPORT_V22_SCHEMA, run_machine_verification_v22


def verify_engine_version(profile: str | None = None) -> str:
    p = resolve_parser_profile(profile)
    return f"public-v532-verify-p_{p}"


VERIFY_ENGINE_VERSION = verify_engine_version()


def run_machine_verification_for_profile(
    *,
    contract_doc: dict[str, Any],
    test_models_doc: dict[str, Any],
    runtime_dir: str | None = None,
    parser_profile: str | None = None,
) -> dict[str, Any]:
    prof = resolve_parser_profile(parser_profile)
    if prof == "v2.1":
        from public_v53_verify.verifier import run_machine_verification  # type: ignore

        rep = dict(
            run_machine_verification(
                contract_doc=contract_doc,
                test_models_doc=test_models_doc,
                runtime_dir=runtime_dir,
            )
        )
        annotated = [annotate_pair_result_unknown_type(p) for p in (rep.get("pair_results") or [])]
        rep["pair_results"] = annotated
        rep["unknown_type_counts"] = summarize_unknown_types(annotated)
        rep["parser_profile"] = "v2.1"
        rep["verifier_version"] = "public-v532-verify-p_v2.1"
        rep["delegated_from"] = "public-v53-verify-v2.1"
        return rep
    return run_machine_verification_v22(
        contract_doc=contract_doc,
        test_models_doc=test_models_doc,
        runtime_dir=runtime_dir,
    )


__all__ = [
    "VERIFY_ENGINE_VERSION",
    "VERIFICATION_REPORT_V22_SCHEMA",
    "verify_engine_version",
    "run_machine_verification_for_profile",
    "run_machine_verification_v22",
]
