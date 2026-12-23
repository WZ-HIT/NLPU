#!/usr/bin/env python3
"""Read-only container CLI for `/run/v53-verify/v53_verify.py` in v5.3.2 (mounted ONLY in `B` and `D`)."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

sys.dont_write_bytecode = True

_THIS_DIR = Path(__file__).resolve().parent


def _bootstrap_container_packages() -> None:
    batch_dir = _THIS_DIR.parent
    if "public_v53" not in sys.modules:
        if (batch_dir / "public_v53" / "__init__.py").is_file():
            if str(batch_dir) not in sys.path:
                sys.path.insert(0, str(batch_dir))
        elif Path("/run/v53-spec-v21/__init__.py").is_file():
            sp = importlib.util.spec_from_file_location(
                "public_v53",
                "/run/v53-spec-v21/__init__.py",
                submodule_search_locations=["/run/v53-spec-v21"],
            )
            if sp and sp.loader:
                m = importlib.util.module_from_spec(sp)
                sys.modules["public_v53"] = m
                sp.loader.exec_module(m)

    if "public_v53_verify" not in sys.modules:
        if (batch_dir / "public_v53_verify" / "__init__.py").is_file():
            if str(batch_dir) not in sys.path:
                sys.path.insert(0, str(batch_dir))
        elif Path("/run/v53-verify-v21/__init__.py").is_file():
            sp = importlib.util.spec_from_file_location(
                "public_v53_verify",
                "/run/v53-verify-v21/__init__.py",
                submodule_search_locations=["/run/v53-verify-v21"],
            )
            if sp and sp.loader:
                m = importlib.util.module_from_spec(sp)
                sys.modules["public_v53_verify"] = m
                sp.loader.exec_module(m)

    if "public_v532" not in sys.modules:
        if (batch_dir / "public_v532" / "__init__.py").is_file():
            if str(batch_dir) not in sys.path:
                sys.path.insert(0, str(batch_dir))
        elif Path("/run/v53-spec/__init__.py").is_file():
            sp = importlib.util.spec_from_file_location(
                "public_v532",
                "/run/v53-spec/__init__.py",
                submodule_search_locations=["/run/v53-spec"],
            )
            if sp and sp.loader:
                m = importlib.util.module_from_spec(sp)
                sys.modules["public_v532"] = m
                sp.loader.exec_module(m)

    if "public_v532_verify" not in sys.modules:
        if (batch_dir / "public_v532_verify" / "__init__.py").is_file():
            if str(batch_dir) not in sys.path:
                sys.path.insert(0, str(batch_dir))
        else:
            sp_v = importlib.util.spec_from_file_location(
                "public_v532_verify",
                str(_THIS_DIR / "__init__.py"),
                submodule_search_locations=[str(_THIS_DIR)],
            )
            if sp_v and sp_v.loader:
                mv = importlib.util.module_from_spec(sp_v)
                sys.modules["public_v532_verify"] = mv
                sp_v.loader.exec_module(mv)


_bootstrap_container_packages()

from public_v532 import resolve_parser_profile, update_obligation_matrix, validate_contract_document  # type: ignore
from public_v532_verify import run_machine_verification_for_profile, verify_engine_version  # type: ignore

DEFAULT_TELEMETRY_PATH = Path("/scratch/.v53_telemetry.jsonl")


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append_telemetry(telemetry_path: Path | None, event: str, payload: dict[str, Any]) -> None:
    target = telemetry_path or DEFAULT_TELEMETRY_PATH
    try:
        if target.parent.is_dir():
            with target.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {"ts": _now_utc(), "tool": "v532_verify", "event": event, **payload},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
    except OSError:
        pass


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def cmd_selftest(args: argparse.Namespace) -> int:
    prof = resolve_parser_profile()
    ver = verify_engine_version(prof)
    c_doc = validate_contract_document(
        {
            "clauses": [
                {
                    "clause_id": "C1",
                    "source_kind": "NL_EXPLICIT",
                    "summary": "Remove trailing dot.",
                    "provenance": {"task_quote": "Remove trailing dot"},
                    "target_anchor": {"symbol": "warn_msg"},
                    "scope_predicate": {"default_change_state": "CHANGED"},
                    "old_behavior": {"kind": "str_endswith", "value": "."},
                    "new_behavior": {
                        "kind": "all_of",
                        "predicates": [
                            {"kind": "str_contains", "value": "connection failed"},
                            {"kind": "str_not_endswith", "value": "."},
                        ],
                    },
                }
            ]
        }
    )
    m_doc = {
        "test_models": [
            {
                "test_id": "tests/test_cmd.py::test_warn",
                "extension_role_hint": "CLEAR_OWNER",
                "uncertainty_flags": [],
                "repo_gates": {"filterwarnings_error": False},
                "input_organization": {"has_static_parametrize": False},
                "execution_instances": [
                    {
                        "row_index": None,
                        "env_bindings": {},
                        "target_callsites": [
                            {"target_symbol": "warn_msg", "callsite_line": 10, "bound_args": {}, "has_star_unpack": False}
                        ],
                        "assertions": [
                            {
                                "lineno": 12,
                                "predicate": {"kind": "str_contains", "value": "connection failed"},
                                "verified_origin": {"target_symbol": "warn_msg", "callsite_line": 10, "projection": "direct"},
                            }
                        ],
                    }
                ],
            }
        ]
    }
    rep = run_machine_verification_for_profile(
        contract_doc=c_doc,
        test_models_doc=m_doc,
        runtime_dir=args.runtime,
        parser_profile=prof,
    )
    pr = rep["pair_results"][0]
    ok = pr["weak_assertion_status"] == "WEAK_ASSERTION"
    print(
        json.dumps(
            {
                "version": ver,
                "parser_profile": prof,
                "ok": ok,
                "sample_verdict": pr["weak_assertion_status"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if ok else 1


def cmd_check(args: argparse.Namespace) -> int:
    prof = resolve_parser_profile()
    ver = verify_engine_version(prof)
    c_doc = _read_json(Path(args.contract))
    if "normalized_clauses" not in c_doc:
        repo = Path(args.repository) if args.repository and Path(args.repository).is_dir() else None
        c_doc = validate_contract_document(c_doc, repo_root=repo)
    m_doc = _read_json(Path(args.models))
    report = run_machine_verification_for_profile(
        contract_doc=c_doc,
        test_models_doc=m_doc,
        runtime_dir=args.runtime,
        parser_profile=prof,
    )
    report["parser_profile"] = prof
    report["verifier_version"] = ver
    if args.out:
        _write_json(Path(args.out), report)

    if args.matrix and Path(args.matrix).is_file():
        mat = _read_json(Path(args.matrix))
        cell_upds = [
            {
                "clause_id": pr["clause_id"],
                "test_id": pr["test_id"],
                "impact_state": pr["impact_state"],
                "extension_state": pr["extension_state"],
                "evidence_source": f"machine_verifier_{ver}",
                "witness_or_ref": pr["witness"],
            }
            for pr in report["pair_results"]
        ]
        cand_ids = [tm["test_id"] for tm in (m_doc.get("test_models") or [])]
        upd_res = update_obligation_matrix(mat, new_candidates=cand_ids, cell_updates=cell_upds, advance_iteration=False)
        _write_json(Path(args.matrix), upd_res["matrix"])

    vm = report["verification_metrics"]
    compact_pairs = [
        {
            "clause_id": p["clause_id"],
            "test_id": p["test_id"],
            "scope_status": p["scope_status"],
            "conflict_status": p["conflict_status"],
            "weak_assertion_status": p["weak_assertion_status"],
            "caller_preserved_status": p["caller_preserved_status"],
            "impact_state": p["impact_state"],
            "extension_state": p["extension_state"],
            "joint_decision": p["joint_decision"],
            "funnel_stage": p.get("funnel_stage"),
            "unknown_type": p.get("unknown_type"),
        }
        for p in report["pair_results"]
    ]
    report_sha = hashlib.sha256(
        json.dumps(compact_pairs, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    _append_telemetry(
        args.telemetry,
        "machine_verify_check",
        {
            "verifier_version": ver,
            "parser_profile": prof,
            "modeler_version": report.get("modeler_version"),
            "out_path": str(args.out) if args.out else None,
            "contract_path": str(args.contract),
            "models_path": str(args.models),
            "report_sha256": report_sha,
            "total_pairs": vm["total_pairs"],
            "satisfiability_rate": vm["satisfiability_rate"],
            "proven_conflict_count": vm["proven_conflict_count"],
            "finite_sample_conflict_witness_count": vm["finite_sample_conflict_witness_count"],
            "hypothetical_conflict_no_old_model_count": vm["hypothetical_conflict_no_old_model_count"],
            "valid_weak_witness_count": vm["valid_weak_witness_count"],
            "preserved_counterevidence_count": vm["preserved_counterevidence_count"],
            "unknown_count": vm["unknown_count"],
            "unknown_type_counts": report.get("unknown_type_counts") or {},
            "verification_funnel": report["verification_funnel"],
            "compact_pairs": compact_pairs,
        },
    )

    out_str = json.dumps(report, indent=2, ensure_ascii=False)
    max_b = max(2048, min(int(args.max_bytes), 24576))
    if len(out_str.encode("utf-8")) <= max_b:
        print(out_str)
    else:
        compact = {
            "schema": report["schema"],
            "parser_profile": prof,
            "verifier_version": ver,
            "truncated_stdout": True,
            "full_report_saved_to": str(args.out) if args.out else None,
            "verification_metrics": report["verification_metrics"],
            "verification_funnel": report["verification_funnel"],
            "unknown_type_counts": report.get("unknown_type_counts") or {},
            "clause_coverage": report["clause_coverage"],
            "per_test_summary": report["per_test_summary"],
        }
        print(json.dumps(compact, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--runtime", default=None, help="Optional path to /run/fv-runtime (Z3)")
    common.add_argument("--telemetry", type=Path, default=None)
    common.add_argument("--max-bytes", type=int, default=12000)

    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("selftest", parents=[common])

    p_chk = sub.add_parser("check", parents=[common])
    p_chk.add_argument("--repository", default="/workspace")
    p_chk.add_argument("--contract", default="/scratch/validated_contract.json")
    p_chk.add_argument("--models", default="/scratch/test_models.json")
    p_chk.add_argument("--matrix", default="/scratch/obligation_matrix.json")
    p_chk.add_argument("--out", default="/scratch/verification_report.json")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "selftest":
        return cmd_selftest(args)
    return cmd_check(args)


if __name__ == "__main__":
    sys.exit(main())
