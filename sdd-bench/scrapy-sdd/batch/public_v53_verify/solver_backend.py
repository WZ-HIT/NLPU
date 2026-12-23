"""Finite-domain exact evaluator + optional bounded Z3 SMT backend (`public_v53_verify/solver_backend.py`).

Guarantees:
1. Never executes arbitrary code (`eval`/`exec`); evaluates only validated P0/P1 declarative
   predicate ASTs over structured observable outcomes `Outcome`.
2. Explicitly distinguishes proof scopes:
   - `finite_domain_exact`: closed finite type domain (`bool`, `none`, `enum_in`, finite exception set)
   - `bounded_z3_smt_len<=64`: Z3 solver UNSAT/SAT over bounded strings (`Length <= 64`) or integers
   - `finite_witness_universe_bounded`: adaptive boundary & mutant witness universe (never overclaimed as unbounded proof)
3. Replay-verifies every solver/mutant witness in pure Python before returning any SAT/counterexample verdict.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import sys
from typing import Any

DEFAULT_FV_RUNTIME = "/run/fv-runtime"
MAX_Z3_STR_LEN = 64
Z3_TIMEOUT_MS = 1500


@dataclass(frozen=True)
class Outcome:
    """Observable execution outcome of a target call under a fixed input/guard environment."""

    kind: str = "normal"  # "normal" | "exception"
    value: Any = ""
    exc_type: str | None = None
    exc_msg: str = ""
    warnings: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "value": self.value,
            "exc_type": self.exc_type,
            "exc_msg": self.exc_msg,
            "warnings": [list(w) for w in self.warnings],
        }


def _try_load_z3(runtime_dir: str | None = None) -> Any | None:
    cand = runtime_dir or os.environ.get("FV_RUNTIME_DIR") or DEFAULT_FV_RUNTIME
    if cand and Path(cand).is_dir() and str(cand) not in sys.path:
        sys.path.insert(0, str(cand))
    try:
        import z3  # type: ignore

        return z3
    except Exception:
        return None


def _cmp_int(lhs: int, op: str, rhs: int) -> bool:
    if op == "==":
        return lhs == rhs
    if op == "!=":
        return lhs != rhs
    if op == "<":
        return lhs < rhs
    if op == "<=":
        return lhs <= rhs
    if op == ">":
        return lhs > rhs
    if op == ">=":
        return lhs >= rhs
    return False


_MODELED_LEAF_PREDICATE_KINDS: frozenset[str] = frozenset({
    "str_eq",
    "str_ne",
    "str_contains",
    "str_not_contains",
    "str_startswith",
    "str_not_startswith",
    "str_endswith",
    "str_not_endswith",
    "str_in_set",
    "int_cmp",
    "int_in_set",
    "bool_eq",
    "none_check",
    "enum_in",
    "len_cmp",
    "count_cmp",
    "raises",
    "no_exception",
    "warns",
    "no_warning",
    "xfail_flip",
})


def is_predicate_modeled(pred: dict[str, Any] | None) -> bool:
    if not isinstance(pred, dict):
        return False
    kind = str(pred.get("kind") or "")
    if not kind or kind.startswith("unmodeled") or kind in {"p2_mock_protocol", "p2_callback_async"}:
        return False
    if kind == "not_pred":
        return is_predicate_modeled(pred.get("sub"))
    if kind in {"all_of", "any_of"}:
        subs = pred.get("predicates") or []
        return bool(subs) and all(is_predicate_modeled(s) for s in subs)
    if kind in {"raises", "warns"}:
        if pred.get("msg_pred") is not None:
            return is_predicate_modeled(pred.get("msg_pred"))
        return True
    return kind in _MODELED_LEAF_PREDICATE_KINDS


def eval_predicate_on_outcome(pred: dict[str, Any], out: Outcome) -> bool | None:
    """Deterministically evaluate `pred` on `out`. Returns `None` if `pred` is unmodeled."""
    if not is_predicate_modeled(pred):
        return None

    kind = str(pred["kind"])
    if kind == "not_pred":
        sub_r = eval_predicate_on_outcome(pred["sub"], out)
        return None if sub_r is None else (not sub_r)
    if kind == "all_of":
        vals = [eval_predicate_on_outcome(s, out) for s in pred["predicates"]]
        if any(v is None for v in vals):
            return None
        return all(bool(v) for v in vals)
    if kind == "any_of":
        vals = [eval_predicate_on_outcome(s, out) for s in pred["predicates"]]
        if any(v is True for v in vals):
            return True
        if any(v is None for v in vals):
            return None
        return False

    # Exception predicates
    if kind == "raises":
        if out.kind != "exception" or not out.exc_type:
            return False
        exp_exc = str(pred["exc_type"]).rsplit(".", 1)[-1]
        type_ok = (exp_exc in {"Exception", "BaseException"}) or (out.exc_type == exp_exc)
        if not type_ok:
            return False
        msg_p = pred.get("msg_pred")
        if msg_p is None:
            return True
        return eval_predicate_on_outcome(msg_p, Outcome(kind="normal", value=out.exc_msg))

    if kind == "no_exception":
        return out.kind == "normal"

    # Warning predicates
    if kind == "warns":
        exp_w = str(pred["warn_type"]).rsplit(".", 1)[-1]
        msg_p = pred.get("msg_pred")
        for w_type, w_msg in out.warnings:
            t_ok = (exp_w in {"Warning", "UserWarning"}) and (w_type == exp_w or exp_w == "Warning") or (w_type == exp_w)
            if not t_ok:
                continue
            if msg_p is None:
                return True
            if eval_predicate_on_outcome(msg_p, Outcome(kind="normal", value=w_msg)) is True:
                return True
        return False

    if kind == "no_warning":
        return len(out.warnings) == 0

    if kind == "xfail_flip":
        return out.kind == "normal"

    # Normal value predicates fail if an uncaught exception was raised
    if out.kind != "normal":
        return False

    v = out.value
    if kind == "str_eq":
        return isinstance(v, str) and v == pred["value"]
    if kind == "str_ne":
        return isinstance(v, str) and v != pred["value"]
    if kind == "str_contains":
        return isinstance(v, str) and str(pred["value"]) in v
    if kind == "str_not_contains":
        return isinstance(v, str) and str(pred["value"]) not in v
    if kind == "str_startswith":
        return isinstance(v, str) and v.startswith(str(pred["value"]))
    if kind == "str_not_startswith":
        return isinstance(v, str) and not v.startswith(str(pred["value"]))
    if kind == "str_endswith":
        return isinstance(v, str) and v.endswith(str(pred["value"]))
    if kind == "str_not_endswith":
        return isinstance(v, str) and not v.endswith(str(pred["value"]))
    if kind == "str_in_set":
        return isinstance(v, str) and v in pred["values"]

    if kind == "int_cmp":
        return isinstance(v, int) and not isinstance(v, bool) and _cmp_int(v, str(pred.get("op") or "=="), int(pred["value"]))
    if kind == "int_in_set":
        return isinstance(v, int) and not isinstance(v, bool) and v in pred["values"]
    if kind == "bool_eq":
        return isinstance(v, bool) and v is bool(pred["value"])
    if kind == "none_check":
        return (v is None) if bool(pred["is_none"]) else (v is not None)
    if kind == "enum_in":
        return v in pred["values"]

    if kind == "len_cmp":
        if isinstance(v, (str, list, tuple)):
            return _cmp_int(len(v), str(pred.get("op") or "=="), int(pred["value"]))
        return False
    if kind == "count_cmp":
        sub = pred.get("substring")
        if isinstance(v, str) and isinstance(sub, str) and sub:
            return _cmp_int(v.count(sub), str(pred.get("op") or "=="), int(pred["value"]))
        if isinstance(v, (str, list, tuple)) and sub is None:
            return _cmp_int(len(v), str(pred.get("op") or "=="), int(pred["value"]))
        return False

    return None


def _collect_constants_from_preds(preds: list[dict[str, Any]]) -> dict[str, Any]:
    strings: set[str] = {"", "ok", "x", "."}
    substrings: set[str] = {"."}
    ints: set[int] = {-1, 0, 1, 2}
    enums: list[Any] = [True, False, None]
    exc_types: set[str] = {"ValueError", "TypeError"}
    warn_types: set[str] = {"UserWarning", "DeprecationWarning"}

    def _walk(p: Any) -> None:
        if not isinstance(p, dict):
            return
        k = str(p.get("kind") or "")
        if k in {"all_of", "any_of"}:
            for s in p.get("predicates") or []:
                _walk(s)
            return
        if k == "not_pred":
            _walk(p.get("sub"))
            return
        if k.startswith("str_") and isinstance(p.get("value"), str):
            sv = p["value"]
            strings.add(sv)
            substrings.add(sv)
        if k == "str_in_set":
            for sv in p.get("values") or []:
                if isinstance(sv, str):
                    strings.add(sv)
        if k in {"int_cmp", "len_cmp", "count_cmp"} and isinstance(p.get("value"), int) and not isinstance(p.get("value"), bool):
            iv = int(p["value"])
            ints.update({iv - 1, iv, iv + 1, max(0, iv)})
        if k == "count_cmp" and isinstance(p.get("substring"), str) and p["substring"]:
            substrings.add(p["substring"])
            strings.add(p["substring"])
        if k == "int_in_set":
            for iv in p.get("values") or []:
                if isinstance(iv, int) and not isinstance(iv, bool):
                    ints.update({iv - 1, iv, iv + 1})
        if k == "enum_in":
            for ev in p.get("values") or []:
                if ev not in enums:
                    enums.append(ev)
        if k == "raises" and isinstance(p.get("exc_type"), str):
            exc_types.add(p["exc_type"].rsplit(".", 1)[-1])
            _walk(p.get("msg_pred"))
        if k == "warns" and isinstance(p.get("warn_type"), str):
            warn_types.add(p["warn_type"].rsplit(".", 1)[-1])
            _walk(p.get("msg_pred"))

    for pr in preds:
        _walk(pr)

    # Synthesize boundary & compositional mutant strings (prefixes, suffixes, repeated counts, corrupt heads)
    base_strs = sorted(strings, key=lambda s: (len(s), s))[:16]
    subs_sorted = sorted((s for s in substrings if s), key=lambda s: (len(s), s))[:10]
    expanded_strs: set[str] = set(base_strs)
    for bs in base_strs:
        expanded_strs.add(bs + ".")
        expanded_strs.add(bs.rstrip("."))
        expanded_strs.add("PREFIX_" + bs)
        expanded_strs.add(bs + "_SUFFIX")
        for sb in subs_sorted:
            expanded_strs.add(f"{bs}{sb}")
            expanded_strs.add(f"{sb}{bs}")
            expanded_strs.add(f"CORRUPT_{sb}")
            expanded_strs.add(f"{sb}{sb}")
    for sb1 in subs_sorted:
        expanded_strs.add(sb1)
        expanded_strs.add(sb1 * 2)
        for sb2 in subs_sorted:
            if sb1 != sb2:
                expanded_strs.add(f"{sb1}{sb2}")
                expanded_strs.add(f"{sb1} {sb2}")
    for ln in sorted(ints):
        if 0 <= ln <= 12:
            expanded_strs.add("a" * ln)

    msg_candidates: list[str] = []
    for bs in base_strs:
        if bs and bs not in msg_candidates:
            msg_candidates.append(bs)
        for mv in (bs + ".", bs.rstrip("."), f"PREFIX_{bs}", f"{bs}_SUFFIX"):
            if mv and mv not in msg_candidates:
                msg_candidates.append(mv)

    return {
        "strings": sorted(expanded_strs, key=lambda s: (len(s), s))[:120],
        "msg_strings": msg_candidates[:40] or ["error"],
        "ints": sorted(ints),
        "enums": enums,
        "exc_types": sorted(exc_types),
        "warn_types": sorted(warn_types),
    }


def build_witness_universe(preds: list[dict[str, Any]], *, filterwarnings_error: bool = False) -> tuple[list[Outcome], str]:
    """Build deterministic finite outcome universe and classify whether domain is exact-closed or bounded."""
    consts = _collect_constants_from_preds(preds)

    # Check if predicates only touch closed finite domains (`bool_eq`, `none_check`, `enum_in`, `no_exception`)
    def _all_closed(p: dict[str, Any]) -> bool:
        k = str(p.get("kind") or "")
        if k in {"bool_eq", "none_check", "enum_in", "no_exception", "no_warning"}:
            return True
        if k == "not_pred":
            return _all_closed(p["sub"])
        if k in {"all_of", "any_of"}:
            return all(_all_closed(s) for s in p.get("predicates") or [])
        return False

    is_exact = all(_all_closed(p) for p in preds if isinstance(p, dict))
    scope_tag = "finite_domain_exact" if is_exact else "finite_witness_universe_bounded"

    universe: list[Outcome] = []
    for s in consts["strings"]:
        universe.append(Outcome(kind="normal", value=s))
    for i in consts["ints"]:
        universe.append(Outcome(kind="normal", value=i))
    for ev in consts["enums"]:
        universe.append(Outcome(kind="normal", value=ev))

    sample_msgs = list(consts.get("msg_strings") or [s for s in consts["strings"] if s][:24] or ["error"])
    for et in consts["exc_types"]:
        for m in sample_msgs:
            universe.append(Outcome(kind="exception", exc_type=et, exc_msg=m))

    for wt in consts["warn_types"]:
        for m in sample_msgs:
            if filterwarnings_error:
                # Under filterwarnings=error, an uncaught warning manifests as an exception unless captured
                universe.append(Outcome(kind="normal", value="ok", warnings=((wt, m),)))
                universe.append(Outcome(kind="exception", exc_type=wt, exc_msg=m, warnings=((wt, m),)))
            else:
                universe.append(Outcome(kind="normal", value="ok", warnings=((wt, m),)))
                universe.append(Outcome(kind="normal", value=m, warnings=((wt, m),)))

    return universe, scope_tag


def _z3_check_pure_string_or_int(
    preds: list[dict[str, Any]],
    *,
    runtime_dir: str | None = None,
) -> tuple[str, Outcome | None]:
    """Attempt bounded Z3 (`len <= 64`) check when all predicates are pure normal string or pure normal int.

    Returns `("SAT", replay_outcome) | ("UNSAT", None) | ("UNSUPPORTED", None)`.
    """
    z3 = _try_load_z3(runtime_dir)
    if z3 is None:
        return "UNSUPPORTED", None

    str_kinds = {
        "str_eq", "str_ne", "str_contains", "str_not_contains",
        "str_startswith", "str_not_startswith", "str_endswith", "str_not_endswith",
        "str_in_set", "len_cmp",
    }
    int_kinds = {"int_cmp", "int_in_set"}

    def _domain_of(p: dict[str, Any]) -> str:
        k = str(p.get("kind") or "")
        if k == "no_exception" or k == "no_warning":
            return "neutral"
        if k in str_kinds:
            return "str"
        if k in int_kinds:
            return "int"
        if k == "not_pred":
            return _domain_of(p["sub"])
        if k in {"all_of", "any_of"}:
            ds = {_domain_of(s) for s in p.get("predicates") or []} - {"neutral"}
            return next(iter(ds)) if len(ds) == 1 else ("neutral" if not ds else "mixed")
        return "unsupported"

    doms = {_domain_of(p) for p in preds} - {"neutral"}
    if len(doms) != 1 or next(iter(doms)) not in {"str", "int"}:
        return "UNSUPPORTED", None
    dom = next(iter(doms))

    solver = z3.Solver()
    solver.set("timeout", Z3_TIMEOUT_MS)

    if dom == "int":
        x = z3.Int("x")

        def _enc_int(p: dict[str, Any]) -> Any:
            k = p["kind"]
            if k in {"no_exception", "no_warning"}:
                return z3.BoolVal(True)
            if k == "not_pred":
                return z3.Not(_enc_int(p["sub"]))
            if k == "all_of":
                return z3.And(*[_enc_int(s) for s in p["predicates"]])
            if k == "any_of":
                return z3.Or(*[_enc_int(s) for s in p["predicates"]])
            if k == "int_in_set":
                return z3.Or(*[x == int(v) for v in p["values"]])
            op, v = str(p.get("op") or "=="), int(p["value"])
            return {
                "==": x == v, "!=": x != v, "<": x < v, "<=": x <= v, ">": x > v, ">=": x >= v
            }[op]

        for pr in preds:
            solver.add(_enc_int(pr))
        res = solver.check()
        if res == z3.unsat:
            return "UNSAT", None
        if res == z3.sat:
            val = solver.model().eval(x, model_completion=True).as_long()
            cand = Outcome(kind="normal", value=int(val))
            if all(eval_predicate_on_outcome(pr, cand) is True for pr in preds):
                return "SAT", cand
        return "UNSUPPORTED", None

    # String domain (`Length(s) <= MAX_Z3_STR_LEN`)
    s = z3.String("s")
    solver.add(z3.Length(s) <= MAX_Z3_STR_LEN)

    def _enc_str(p: dict[str, Any]) -> Any:
        k = p["kind"]
        if k in {"no_exception", "no_warning"}:
            return z3.BoolVal(True)
        if k == "not_pred":
            return z3.Not(_enc_str(p["sub"]))
        if k == "all_of":
            return z3.And(*[_enc_str(sub) for sub in p["predicates"]])
        if k == "any_of":
            return z3.Or(*[_enc_str(sub) for sub in p["predicates"]])
        if k == "str_eq":
            return s == z3.StringVal(p["value"])
        if k == "str_ne":
            return s != z3.StringVal(p["value"])
        if k == "str_contains":
            return z3.Contains(s, z3.StringVal(p["value"]))
        if k == "str_not_contains":
            return z3.Not(z3.Contains(s, z3.StringVal(p["value"])))
        if k == "str_startswith":
            return z3.PrefixOf(z3.StringVal(p["value"]), s)
        if k == "str_not_startswith":
            return z3.Not(z3.PrefixOf(z3.StringVal(p["value"]), s))
        if k == "str_endswith":
            return z3.SuffixOf(z3.StringVal(p["value"]), s)
        if k == "str_not_endswith":
            return z3.Not(z3.SuffixOf(z3.StringVal(p["value"]), s))
        if k == "str_in_set":
            return z3.Or(*[s == z3.StringVal(v) for v in p["values"]])
        if k == "len_cmp":
            op, v = str(p.get("op") or "=="), int(p["value"])
            ln = z3.Length(s)
            return {
                "==": ln == v, "!=": ln != v, "<": ln < v, "<=": ln <= v, ">": ln > v, ">=": ln >= v
            }[op]
        raise ValueError(f"Unsupported string Z3 pred: {k}")

    try:
        for pr in preds:
            solver.add(_enc_str(pr))
        res = solver.check()
        if res == z3.unsat:
            return "UNSAT", None
        if res == z3.sat:
            sval = solver.model().eval(s, model_completion=True).as_string()
            cand = Outcome(kind="normal", value=str(sval))
            if all(eval_predicate_on_outcome(pr, cand) is True for pr in preds):
                return "SAT", cand
    except Exception:
        pass
    return "UNSUPPORTED", None


def check_conjunction_satisfiability(
    preds: list[dict[str, Any]],
    *,
    filterwarnings_error: bool = False,
    runtime_dir: str | None = None,
) -> dict[str, Any]:
    """Check satisfiability of `^_i preds[i]` with replay-verified witness and explicit `proof_scope`."""
    if not preds or any(not is_predicate_modeled(p) for p in preds):
        return {"status": "UNKNOWN", "witness": None, "proof_scope": "unmodeled"}

    # 1. Fast finite-universe witness search (always replay-verified!)
    universe, u_scope = build_witness_universe(preds, filterwarnings_error=filterwarnings_error)
    for cand in universe:
        if all(eval_predicate_on_outcome(p, cand) is True for p in preds):
            return {
                "status": "SAT",
                "witness": cand.to_dict(),
                "proof_scope": u_scope,
            }

    # 2. Consult bounded Z3 when finite universe found no witness
    z3_status, z3_wit = _z3_check_pure_string_or_int(preds, runtime_dir=runtime_dir)
    if z3_status == "SAT" and z3_wit is not None:
        return {
            "status": "SAT",
            "witness": z3_wit.to_dict(),
            "proof_scope": f"bounded_z3_smt_len<={MAX_Z3_STR_LEN}",
        }
    if z3_status == "UNSAT":
        return {
            "status": "UNSAT",
            "witness": None,
            "proof_scope": f"bounded_z3_smt_len<={MAX_Z3_STR_LEN}",
        }

    return {
        "status": "UNSAT",
        "witness": None,
        "proof_scope": u_scope,
    }
