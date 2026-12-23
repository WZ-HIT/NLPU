#!/usr/bin/env python3
"""Read-only container CLI for `/run/v53-spec/v53_tool.py` in v5.3.2 (`{A, B, C, D}`).

Switches deterministically between `parser_profile="v2.1"` (delegating `model-tests` to frozen
`public_v53.test_modeler`) and `parser_profile="v2.2"` (`test_modeler_v22` cross-file enhancer)
via `_profile_config.py` or `V532_PARSER_PROFILE`.
"""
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


def _bootstrap_public_v532() -> None:
    if "public_v53" not in sys.modules:
        if (_THIS_DIR.parent / "public_v53" / "__init__.py").is_file():
            if str(_THIS_DIR.parent) not in sys.path:
                sys.path.insert(0, str(_THIS_DIR.parent))
        elif Path("/run/v53-spec-v21/__init__.py").is_file():
            sp_b = importlib.util.spec_from_file_location(
                "public_v53",
                "/run/v53-spec-v21/__init__.py",
                submodule_search_locations=["/run/v53-spec-v21"],
            )
            if sp_b and sp_b.loader:
                mb = importlib.util.module_from_spec(sp_b)
                sys.modules["public_v53"] = mb
                sp_b.loader.exec_module(mb)

    if "public_v532" in sys.modules:
        return
    if (_THIS_DIR.parent / "public_v532" / "__init__.py").is_file():
        if str(_THIS_DIR.parent) not in sys.path:
            sys.path.insert(0, str(_THIS_DIR.parent))
        return
    spec = importlib.util.spec_from_file_location(
        "public_v532",
        str(_THIS_DIR / "__init__.py"),
        submodule_search_locations=[str(_THIS_DIR)],
    )
    if spec and spec.loader:
        mod = importlib.util.module_from_spec(spec)
        sys.modules["public_v532"] = mod
        spec.loader.exec_module(mod)


if __package__:
    from . import (
        apply_delta_to_p0,
        init_obligation_matrix,
        model_tests_for_profile,
        resolve_parser_profile,
        resolve_test_identities,
        spec_engine_version,
        summarize_obligation_matrix,
        update_obligation_matrix,
        validate_contract_document,
    )
else:
    _bootstrap_public_v532()
    from public_v532 import (  # type: ignore[no-redef]
        apply_delta_to_p0,
        init_obligation_matrix,
        model_tests_for_profile,
        resolve_parser_profile,
        resolve_test_identities,
        spec_engine_version,
        summarize_obligation_matrix,
        update_obligation_matrix,
        validate_contract_document,
    )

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
                        {"ts": _now_utc(), "tool": "v532_spec", "event": event, **payload},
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


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def cmd_selftest(args: argparse.Namespace) -> int:
    prof = resolve_parser_profile()
    ver = spec_engine_version(prof)
    sample = {
        "clauses": [
            {
                "clause_id": "C1",
                "source_kind": "NL_EXPLICIT",
                "summary": "Remove trailing period from warning message.",
                "provenance": {"task_quote": "Remove trailing period"},
                "target_anchor": {"symbol": "check_history"},
                "scope_predicate": {"default_change_state": "CHANGED"},
                "old_behavior": {"kind": "str_endswith", "value": "."},
                "new_behavior": {"kind": "str_not_endswith", "value": "."},
            }
        ]
    }
    res = validate_contract_document(sample, repo_root=None)
    ok = bool(res["ok"])
    print(json.dumps({"version": ver, "parser_profile": prof, "ok": ok}, ensure_ascii=False))
    return 0 if ok else 1


def cmd_validate_contract(args: argparse.Namespace) -> int:
    prof = resolve_parser_profile()
    ver = spec_engine_version(prof)
    doc = _read_json(Path(args.contract))
    repo = Path(args.repository) if args.repository else None
    res = validate_contract_document(doc, repo_root=repo)
    res["parser_profile"] = prof
    res["spec_engine_version"] = ver
    if args.out:
        _write_json(Path(args.out), res)
    _append_telemetry(
        args.telemetry,
        "validate_contract",
        {
            "version": ver,
            "parser_profile": prof,
            "ok": res["ok"],
            "out_path": str(args.out) if args.out else None,
            "content_sha256": _canonical_sha256(res.get("normalized_clauses") or []),
            "quality_metrics": res["quality_metrics"],
        },
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["ok"] else 2


def cmd_model_tests(args: argparse.Namespace) -> int:
    prof = resolve_parser_profile()
    ver = spec_engine_version(prof)
    repo = Path(args.repository)
    contract_doc = _read_json(Path(args.contract)) if (args.contract and Path(args.contract).is_file()) else None
    raw_ids: list[str] = []
    if args.tests:
        raw_ids.extend([x.strip() for x in args.tests.split(",") if x.strip()])
    if args.tests_json and Path(args.tests_json).is_file():
        loaded = _read_json(Path(args.tests_json))
        if isinstance(loaded, list):
            raw_ids.extend([str(x).strip() for x in loaded if str(x).strip()])
        elif isinstance(loaded, dict):
            raw_ids.extend(
                [str(x).strip() for x in (loaded.get("testcases") or loaded.get("candidates") or []) if str(x).strip()]
            )

    res = model_tests_for_profile(
        repo_root=repo,
        raw_test_ids=raw_ids,
        contract_doc=contract_doc,
        parser_profile=prof,
    )
    res["parser_profile"] = prof
    res["modeler_version"] = ver
    if args.out:
        _write_json(Path(args.out), res)
    mm = res.get("modeling_metrics") or {}
    _append_telemetry(
        args.telemetry,
        "model_tests",
        {
            "modeler_version": ver,
            "parser_profile": prof,
            "out_path": str(args.out) if args.out else None,
            "content_sha256": _canonical_sha256(res.get("test_models") or []),
            "modeled_method_count": mm.get("modeled_method_count", 0),
            "origin_bound_method_count": mm.get("origin_bound_method_count", 0),
            "origin_semantics_modeled_method_count": mm.get("origin_semantics_modeled_method_count", 0),
            "resolution_source_totals": mm.get("resolution_source_totals") or {},
            "modeled_test_ids": [m["test_id"] for m in res.get("test_models") or []],
            "origin_bound_test_ids": [
                m["test_id"] for m in (res.get("test_models") or []) if m.get("has_verified_call_origin")
            ],
            "origin_semantics_modeled_test_ids": [
                m["test_id"] for m in (res.get("test_models") or []) if m.get("has_modeled_origin_semantics")
            ],
        },
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_init_obligations(args: argparse.Namespace) -> int:
    c_doc = _read_json(Path(args.contract))
    if "normalized_clauses" not in c_doc:
        c_doc = validate_contract_document(c_doc, repo_root=Path(args.repository) if args.repository else None)
    p0_list: list[str] = []
    if args.p0_json and Path(args.p0_json).is_file():
        raw_p0 = _read_json(Path(args.p0_json))
        if isinstance(raw_p0, list):
            p0_list = [str(x) for x in raw_p0]
    mat = init_obligation_matrix(validated_contract=c_doc, initial_p0=p0_list)
    out_p = Path(args.out)
    _write_json(out_p, mat)
    summary = summarize_obligation_matrix(mat)
    _append_telemetry(args.telemetry, "init_obligations", {"parser_profile": resolve_parser_profile(), **summary})
    print(json.dumps({"ok": True, "out": str(out_p), "summary": summary}, indent=2, ensure_ascii=False))
    return 0


def cmd_update_obligations(args: argparse.Namespace) -> int:
    mat_p = Path(args.matrix)
    mat = _read_json(mat_p)
    upd_doc = _read_json(Path(args.updates)) if args.updates else {}
    res = update_obligation_matrix(
        mat,
        new_candidates=upd_doc.get("new_candidates"),
        cell_updates=upd_doc.get("cell_updates"),
        clause_status_updates=upd_doc.get("clause_status_updates"),
        advance_iteration=bool(args.advance_iteration or upd_doc.get("advance_iteration", False)),
    )
    _write_json(mat_p, res["matrix"])
    _append_telemetry(
        args.telemetry,
        "update_obligations",
        {
            "ok": res["ok"],
            "parser_profile": resolve_parser_profile(),
            "iteration": res["summary"]["iteration"],
            "discovered_candidate_count": res["summary"]["discovered_candidate_count"],
            "clause_statuses": res["summary"]["clause_statuses"],
        },
    )
    print(json.dumps({"ok": res["ok"], "errors": res["errors"], "summary": res["summary"]}, indent=2, ensure_ascii=False))
    return 0 if res["ok"] else 2


def cmd_resolve_output(args: argparse.Namespace) -> int:
    repo = Path(args.repository)
    inp = _read_json(Path(args.input_json))
    if args.mode == "full":
        raw_tc = list(inp.get("testcases") or []) if isinstance(inp, dict) else (list(inp) if isinstance(inp, list) else [])
        res = resolve_test_identities(repo, raw_tc)
        payload = {"testcases": res["canonical_ids"], "resolution": res}
    else:
        p0_list = list(_read_json(Path(args.p0_json))) if (args.p0_json and Path(args.p0_json).is_file()) else []
        raw_add = [x["test_id"] if isinstance(x, dict) else str(x) for x in (inp.get("add") or [])]
        raw_rem = [x["test_id"] if isinstance(x, dict) else str(x) for x in (inp.get("remove") or [])]
        delta_res = apply_delta_to_p0(repo_root=repo, canonical_p0=p0_list, raw_add=raw_add, raw_remove=raw_rem)
        payload = {
            "add": delta_res["valid_add"],
            "remove": delta_res["valid_remove"],
            "notes": str(inp.get("notes") or "")[:600],
            "delta_resolution": delta_res,
        }
    if args.out:
        _write_json(Path(args.out), payload)
    _append_telemetry(
        args.telemetry,
        "resolve_output",
        {
            "mode": args.mode,
            "parser_profile": resolve_parser_profile(),
            "final_count": len(payload.get("testcases") or payload.get("add") or []),
        },
    )
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--telemetry", type=Path, default=None)

    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("selftest", parents=[common])

    p_vc = sub.add_parser("validate-contract", parents=[common])
    p_vc.add_argument("--contract", required=True, help="Path to /scratch/contract.json")
    p_vc.add_argument("--repository", default="/workspace")
    p_vc.add_argument("--out", default="/scratch/validated_contract.json")

    p_mt = sub.add_parser("model-tests", parents=[common])
    p_mt.add_argument("--repository", default="/workspace")
    p_mt.add_argument("--tests", default="", help="Comma-separated path::symbol test IDs")
    p_mt.add_argument("--tests-json", default=None, help="Optional JSON file containing test ID list")
    p_mt.add_argument("--contract", default="/scratch/validated_contract.json")
    p_mt.add_argument("--out", default="/scratch/test_models.json")

    p_io = sub.add_parser("init-obligations", parents=[common])
    p_io.add_argument("--contract", default="/scratch/validated_contract.json")
    p_io.add_argument("--repository", default="/workspace")
    p_io.add_argument("--p0-json", default=None)
    p_io.add_argument("--out", default="/scratch/obligation_matrix.json")

    p_uo = sub.add_parser("update-obligations", parents=[common])
    p_uo.add_argument("--matrix", default="/scratch/obligation_matrix.json")
    p_uo.add_argument("--updates", required=True, help="JSON file with new_candidates / cell_updates / clause_status_updates")
    p_uo.add_argument("--advance-iteration", action="store_true")

    p_ro = sub.add_parser("resolve-output", parents=[common])
    p_ro.add_argument("--repository", default="/workspace")
    p_ro.add_argument("--mode", choices=("full", "delta"), required=True)
    p_ro.add_argument("--input-json", required=True)
    p_ro.add_argument("--p0-json", default=None)
    p_ro.add_argument("--out", default=None)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    dispatch = {
        "selftest": cmd_selftest,
        "validate-contract": cmd_validate_contract,
        "model-tests": cmd_model_tests,
        "init-obligations": cmd_init_obligations,
        "update-obligations": cmd_update_obligations,
        "resolve-output": cmd_resolve_output,
    }
    return dispatch[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
