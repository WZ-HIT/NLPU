"""OpenSpec-Routed v4.6 static callsite binder, 3-layer un-truncated evidence pool,
4D Target-Trigger-Expected clause card, pagination viewer, and per-clause review checker.

Stdlib-only (`ast`, `json`, `pathlib`, `re`, `tokenize`), repository-agnostic (zero repo literals),
read-only, zero test execution.
"""
from __future__ import annotations

import ast
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import tokenize
from typing import Any

if __package__:
    from . import repo_graph
else:
    import repo_graph  # type: ignore[no-redef]

CLAUSE_CARD_SCHEMA_B = "spec-card-v4.6-b"
VALID_CLAUSE_REVIEW_TERMINAL_STATES = frozenset({
    "SELECTED",
    "NO_METHOD_EDIT",
    "UNRESOLVED_AFTER_REVIEW",
})
ALL_CLAUSE_REVIEW_STATES = VALID_CLAUSE_REVIEW_TERMINAL_STATES | {"NOT_REVIEWED"}


def build_anchor_score_map(anchor_file_scores: list[tuple[int, str]]) -> dict[str, int]:
    """Deterministically map `{rel_path: max_anchor_score}` from `(score, rel_path)` tuples.
    Fixes the legacy `dict(anchor_file_scores)` `{score: rel_path}` key-inversion bug."""
    out: dict[str, int] = {}
    for score, rel_path in anchor_file_scores:
        if score > out.get(rel_path, 0):
            out[rel_path] = score
    return out


def extract_file_imports(tree: ast.Module, rel_path: str) -> dict[str, str]:
    """Map local imported identifier -> resolved dotted source path inside `rel_path`."""
    imp_map: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            base_mod = (
                repo_graph._resolve_relative_module(rel_path, node.level, node.module)
                if node.level > 0
                else (node.module or "")
            )
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                imp_map[local] = f"{base_mod}.{alias.name}" if base_mod else alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                imp_map[local] = alias.name
    return imp_map


def _extract_parametrize_info(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[bool, list[str], list[str]]:
    is_param = False
    param_names: list[str] = []
    param_literals: list[str] = []
    for dec in fn_node.decorator_list:
        dec_txt = ast.unparse(dec)
        if "parametrize" not in dec_txt:
            continue
        is_param = True
        if isinstance(dec, ast.Call) and dec.args:
            first = dec.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                for raw_p in first.value.split(","):
                    p_clean = raw_p.strip()
                    if p_clean and p_clean not in param_names:
                        param_names.append(p_clean)
            elif isinstance(first, (ast.Tuple, ast.List)):
                for elt in first.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        if elt.value not in param_names:
                            param_names.append(elt.value)
            if len(dec.args) >= 2:
                for c in ast.walk(dec.args[1]):
                    if isinstance(c, ast.Constant) and isinstance(c.value, (str, int, float, bool)):
                        s_val = repr(c.value)
                        if len(s_val) <= 40 and s_val not in param_literals:
                            param_literals.append(s_val)
    return is_param, param_names, param_literals[:16]


def _build_local_var_provenance(fn_node: ast.FunctionDef | ast.AsyncFunctionDef, param_names: list[str]) -> dict[str, dict[str, Any]]:
    """Lightweight 1-hop intra-method variable provenance for receiver/argument type & dict unpacking."""
    prov: dict[str, dict[str, Any]] = {}
    for arg in list(fn_node.args.posonlyargs) + list(fn_node.args.args) + list(fn_node.args.kwonlyargs):
        if arg.arg in param_names:
            prov[arg.arg] = {"kind": "parametrize_arg", "name": arg.arg}
        elif arg.annotation is not None:
            prov[arg.arg] = {"kind": "annotated_arg", "type_expr": ast.unparse(arg.annotation)[:60]}
        elif arg.arg not in {"self", "cls"}:
            prov[arg.arg] = {"kind": "fixture_or_arg", "name": arg.arg}

    for stmt in ast.walk(fn_node):
        target_name: str | None = None
        val_node: ast.AST | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target_name = stmt.targets[0].id
            val_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_name = stmt.target.id
            val_node = stmt.value
            if val_node is None and stmt.annotation is not None:
                prov[target_name] = {"kind": "annotated_var", "type_expr": ast.unparse(stmt.annotation)[:60]}
        if not target_name or val_node is None:
            continue
        inner = val_node.value if isinstance(val_node, ast.Await) else val_node
        if isinstance(inner, ast.Call):
            callee = repo_graph._dotted_expr(inner.func)
            leaf = callee.rsplit(".", 1)[-1] if callee else ""
            prov[target_name] = {
                "kind": "call_result",
                "callee": callee,
                "leaf": leaf,
                "raw": ast.unparse(inner)[:80],
            }
        elif isinstance(inner, ast.Dict):
            static_keys: dict[str, str] = {}
            dynamic = False
            for k_node, v_node in zip(inner.keys, inner.values):
                if k_node is None:
                    dynamic = True
                elif isinstance(k_node, ast.Constant) and isinstance(k_node.value, str):
                    static_keys[k_node.value] = ast.unparse(v_node)[:40]
                else:
                    dynamic = True
            prov[target_name] = {"kind": "dict_literal", "keys": static_keys, "dynamic": dynamic}
        elif isinstance(inner, ast.Call) and repo_graph._dotted_expr(inner.func) == "dict":
            static_keys = {kw.arg: ast.unparse(kw.value)[:40] for kw in inner.keywords if kw.arg}
            prov[target_name] = {"kind": "dict_literal", "keys": static_keys, "dynamic": any(kw.arg is None for kw in inner.keywords)}
    return prov


def _repo_top_packages(dotted_modules: list[str]) -> set[str]:
    pkgs: set[str] = set()
    for dm in dotted_modules:
        top = dm.split(".", 1)[0]
        if top:
            pkgs.add(top)
    return pkgs


def _resolve_call_against_signature(
    call: ast.Call,
    sig_rec: dict[str, Any],
    file_imports: dict[str, str],
    local_prov: dict[str, dict[str, Any]],
    prod_slice: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Resolve `(target_resolution, argument_binding)` for `call` against `sig_rec`.

    `target_resolution`: `RESOLVED | AMBIGUOUS | UNRESOLVED | EXTERNAL`
    Never forces parameter binding when receiver/target identity is `AMBIGUOUS` or `UNRESOLVED`.
    """
    fn_expr = repo_graph._dotted_expr(call.func)
    call_leaf = fn_expr.rsplit(".", 1)[-1] if fn_expr else ""
    target_leaf = sig_rec["leaf"]
    owner_cls = sig_rec.get("owner_class")
    is_method = bool(sig_rec.get("is_method"))
    dotted_mods = prod_slice.get("dotted_modules") or []
    repo_pkgs = _repo_top_packages(dotted_mods)
    leaf_owners = (prod_slice.get("leaf_def_owners") or {}).get(target_leaf, [])

    # Match either method call `.leaf(...)` or constructor call `OwnerClass(...)` when target is `__init__`
    calling_constructor = bool(owner_cls and target_leaf == "__init__" and call_leaf == owner_cls.split(".")[-1])
    if call_leaf != target_leaf and not calling_constructor:
        return "NONE", {}

    resolution = "UNRESOLVED"
    if calling_constructor or not is_method:
        root_name = fn_expr.split(".", 1)[0] if fn_expr else ""
        imp_src = file_imports.get(root_name, "")
        if imp_src:
            imp_top = imp_src.split(".", 1)[0]
            if repo_pkgs and imp_top not in repo_pkgs and not any(imp_src.startswith(dm) for dm in dotted_mods):
                return "EXTERNAL", {}
            resolution = "RESOLVED"
        elif "." not in fn_expr:
            # Bare call in same test file or unqualified symbol
            resolution = "RESOLVED" if len(leaf_owners) <= 1 else "AMBIGUOUS"
        else:
            if repo_pkgs and root_name not in repo_pkgs:
                return "EXTERNAL", {}
            resolution = "RESOLVED"
    else:
        # Method call: inspect receiver expression `recv.method(...)`
        owner_short = owner_cls.split(".")[-1] if owner_cls else ""
        if isinstance(call.func, ast.Attribute):
            recv = call.func.value
            if isinstance(recv, ast.Call):
                r_callee = repo_graph._dotted_expr(recv.func).rsplit(".", 1)[-1]
                if r_callee == owner_short or (r_callee and owner_short and (owner_short in r_callee or r_callee in owner_short)):
                    resolution = "RESOLVED"
                elif r_callee and r_callee[0].isupper() and len(leaf_owners) > 1:
                    resolution = "EXTERNAL"
                else:
                    resolution = "AMBIGUOUS" if len(leaf_owners) > 1 else "UNRESOLVED"
            elif isinstance(recv, ast.Name):
                r_name = recv.id
                imp_src = file_imports.get(r_name, "")
                p_info = local_prov.get(r_name)
                if r_name == owner_short:
                    resolution = "RESOLVED"
                elif imp_src:
                    imp_top = imp_src.split(".", 1)[0]
                    if repo_pkgs and imp_top not in repo_pkgs:
                        return "EXTERNAL", {}
                    if owner_short and imp_src.endswith("." + owner_short):
                        resolution = "RESOLVED"
                    else:
                        resolution = "AMBIGUOUS" if len(leaf_owners) > 1 else "UNRESOLVED"
                elif p_info:
                    p_leaf = str(p_info.get("leaf") or p_info.get("type_expr") or "")
                    p_leaf_clean = p_leaf.rsplit(".", 1)[-1]
                    if owner_short and (
                        p_leaf_clean == owner_short
                        or (len(owner_short) >= 4 and (owner_short in p_leaf_clean or (len(p_leaf_clean) >= 4 and p_leaf_clean in owner_short)))
                    ):
                        resolution = "RESOLVED"
                    elif p_info["kind"] == "call_result" and p_leaf_clean[:1].isupper() and len(leaf_owners) > 1:
                        resolution = "AMBIGUOUS"
                    else:
                        # Untyped fixture/var: cannot safely guarantee receiver class!
                        resolution = "AMBIGUOUS" if len(leaf_owners) > 1 else "UNRESOLVED"
                else:
                    resolution = "AMBIGUOUS" if len(leaf_owners) > 1 else "UNRESOLVED"
            else:
                # Chained attribute e.g. `s.str.match(...)`: check attribute chain against target owner/module hints
                chain_str = repo_graph._dotted_expr(recv)
                if owner_short and owner_short.lower().startswith("string") and chain_str.endswith(".str"):
                    resolution = "RESOLVED"
                else:
                    resolution = "AMBIGUOUS" if len(leaf_owners) > 1 else "UNRESOLVED"

    if resolution in ("AMBIGUOUS", "UNRESOLVED"):
        return resolution, {
            "mode": "UNKNOWN",
            "positional_count": len(call.args),
            "keyword_names": sorted(kw.arg for kw in call.keywords if kw.arg),
            "has_star_args": any(isinstance(a, ast.Starred) for a in call.args),
            "has_kwargs_unpack": any(kw.arg is None for kw in call.keywords),
            "params": {},
        }

    # Exact parameter binding for `RESOLVED` calls
    params_meta: list[dict[str, Any]] = sig_rec.get("params") or []
    pos_slots = [p for p in params_meta if p.get("kind") in ("posonly", "pos_or_kw")]
    by_name = {p["name"]: p for p in params_meta}

    bound: dict[str, dict[str, Any]] = {}
    has_star = False
    for idx, arg_node in enumerate(call.args):
        if isinstance(arg_node, ast.Starred):
            has_star = True
            continue
        expr_s = ast.unparse(arg_node)[:60]
        prov_tag = None
        if isinstance(arg_node, ast.Name) and arg_node.id in local_prov:
            lp = local_prov[arg_node.id]
            prov_tag = f"{lp['kind']}:{lp.get('callee') or lp.get('type_expr') or lp.get('name', '')}"
        if idx < len(pos_slots):
            p_meta = pos_slots[idx]
            p_name = p_meta["name"]
            matches_def = (expr_s == p_meta["default"]) if "default" in p_meta else None
            bound[p_name] = {
                "state": "EXPLICIT_POSITIONAL",
                "expr": expr_s,
                "matches_base_default": matches_def,
                **({"provenance": prov_tag} if prov_tag else {}),
            }

    has_unresolved_kw_unpack = False
    for kw in call.keywords:
        if kw.arg is not None:
            expr_s = ast.unparse(kw.value)[:60]
            prov_tag = None
            if isinstance(kw.value, ast.Name) and kw.value.id in local_prov:
                lp = local_prov[kw.value.id]
                prov_tag = f"{lp['kind']}:{lp.get('callee') or lp.get('type_expr') or lp.get('name', '')}"
            p_meta = by_name.get(kw.arg)
            matches_def = (expr_s == p_meta["default"]) if (p_meta and "default" in p_meta) else None
            bound[kw.arg] = {
                "state": "EXPLICIT_KEYWORD",
                "expr": expr_s,
                "matches_base_default": matches_def,
                **({"provenance": prov_tag} if prov_tag else {}),
            }
        else:
            # `**opts` unpacking
            if isinstance(kw.value, ast.Name) and kw.value.id in local_prov and local_prov[kw.value.id]["kind"] == "dict_literal":
                d_info = local_prov[kw.value.id]
                for k_name, v_expr in d_info["keys"].items():
                    if k_name not in bound:
                        p_meta = by_name.get(k_name)
                        matches_def = (v_expr == p_meta["default"]) if (p_meta and "default" in p_meta) else None
                        bound[k_name] = {
                            "state": "UNPACKED_RESOLVED",
                            "expr": v_expr,
                            "matches_base_default": matches_def,
                            "provenance": f"dict_literal:{kw.value.id}",
                        }
                if d_info.get("dynamic"):
                    has_unresolved_kw_unpack = True
            else:
                has_unresolved_kw_unpack = True

    for p_meta in params_meta:
        p_name = p_meta["name"]
        if p_name in bound:
            continue
        if has_unresolved_kw_unpack and p_meta.get("kind") in ("pos_or_kw", "kwonly"):
            bound[p_name] = {"state": "UNPACKED_UNKNOWN", "matches_base_default": None}
        elif has_star and p_meta.get("kind") in ("posonly", "pos_or_kw"):
            bound[p_name] = {"state": "UNKNOWN", "matches_base_default": None}
        elif "default" in p_meta:
            bound[p_name] = {
                "state": "OMITTED_DEFAULT",
                "default": p_meta["default"],
                "matches_base_default": True,
            }

    states = {v["state"] for v in bound.values()}
    if "UNPACKED_UNKNOWN" in states:
        mode = "UNPACKED_UNKNOWN"
    elif "UNPACKED_RESOLVED" in states:
        mode = "UNPACKED_RESOLVED"
    elif "EXPLICIT_KEYWORD" in states and "EXPLICIT_POSITIONAL" in states:
        mode = "EXPLICIT_MIXED"
    elif "EXPLICIT_KEYWORD" in states:
        mode = "EXPLICIT_KEYWORD"
    elif "EXPLICIT_POSITIONAL" in states:
        mode = "EXPLICIT_POSITIONAL"
    else:
        mode = "OMITTED_DEFAULT"

    # Strict Q3b eligibility check: ONLY when RESOLVED, zero unresolved unpacking,
    # every optional param is OMITTED_DEFAULT (not even explicitly passed or parametrized),
    # and required args do not pass typed factory objects!
    optional_names = [p["name"] for p in params_meta if "default" in p]
    all_optional_omitted = (
        not has_unresolved_kw_unpack
        and not has_star
        and all(bound.get(on, {}).get("state") == "OMITTED_DEFAULT" for on in optional_names)
    )
    has_explicit_nondefault = any(
        v.get("matches_base_default") is False
        for v in bound.values()
    )
    has_typed_call_arg = any(
        str(v.get("provenance", "")).startswith(("call_result:", "parametrize_arg:"))
        for v in bound.values()
    )
    return "RESOLVED", {
        "mode": mode,
        "all_optional_omitted": all_optional_omitted,
        "has_explicit_nondefault": has_explicit_nondefault,
        "has_typed_or_param_arg": has_typed_call_arg,
        "params": bound,
    }


def summarize_method_assertions(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """Extract concise human-readable summary of what `fn_node` actually asserts."""
    items: list[str] = []
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Assert):
            txt = ast.unparse(sub.test)[:70]
            items.append(f"assert:{txt}")
        elif isinstance(sub, ast.Call):
            fn_d = repo_graph._dotted_expr(sub.func)
            leaf = fn_d.rsplit(".", 1)[-1]
            if leaf in {"raises", "assertRaises", "assertRaisesRegex"}:
                exc = repo_graph._dotted_expr(sub.args[0]).rsplit(".", 1)[-1] if sub.args else "Exception"
                m_pat = ""
                for kw in sub.keywords:
                    if kw.arg == "match" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        m_pat = kw.value.value[:40]
                items.append(f"raises:{exc}({m_pat})" if m_pat else f"raises:{exc}")
            elif leaf in {"warns", "assertWarns", "assertWarnsRegex", "deprecated_call"}:
                w = repo_graph._dotted_expr(sub.args[0]).rsplit(".", 1)[-1] if sub.args else "Warning"
                items.append(f"warns:{w}")
            elif leaf.startswith("assert") or leaf.startswith("check_"):
                items.append(f"{leaf}({ast.unparse(sub.args[0])[:45] if sub.args else ''})")
    return items[:6]


def normalize_clauses(
    anchor_doc: dict[str, Any],
    prod_symbols: list[str],
    raw_anchors: list[str],
    literal_phrases: list[str],
    triggers_cli: str | None = None,
    expected_cli: str | None = None,
) -> list[dict[str, Any]]:
    """Parse explicit `clauses` from JSON or synthesize clean default clauses `C1..CK` from CLI anchors."""
    raw_clauses = anchor_doc.get("clauses")
    trig_extra = [t.strip() for t in (triggers_cli or "").split(",") if t.strip()]
    exp_extra = [e.strip() for e in (expected_cli or "").split(",") if e.strip()]

    out: list[dict[str, Any]] = []
    if isinstance(raw_clauses, list) and raw_clauses:
        for idx, c in enumerate(raw_clauses, 1):
            if not isinstance(c, dict):
                continue
            cid = str(c.get("clause") or c.get("id") or f"C{idx}").strip()
            tgt = str(c.get("target") or (prod_symbols[0] if prod_symbols else "")).strip()
            trigs = [str(x).strip() for x in (c.get("triggers") or c.get("trigger_terms") or []) if str(x).strip()]
            if isinstance(c.get("trigger"), str) and c["trigger"].strip():
                trigs.append(c["trigger"].strip())
            elif isinstance(c.get("trigger"), dict):
                for v in c["trigger"].values():
                    if isinstance(v, list):
                        trigs.extend(str(x).strip() for x in v if str(x).strip())
                    elif isinstance(v, str) and v.strip():
                        trigs.append(v.strip())
            exps = [str(x).strip() for x in (c.get("expected_terms") or []) if str(x).strip()]
            if isinstance(c.get("expected"), str) and c["expected"].strip():
                exps.extend(tok for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", c["expected"])[:6])
            out.append({
                "clause": cid,
                "target": tgt,
                "trigger_terms": list(dict.fromkeys(trigs + trig_extra)),
                "expected_terms": list(dict.fromkeys(exps + exp_extra)),
                "has_negative_branch": bool(c.get("has_negative_branch", False)),
            })
        if out:
            return out

    # Synthesize clauses from prod_symbols (or literal_phrases / raw_anchors fallback)
    if prod_symbols:
        for idx, ps in enumerate(prod_symbols[:6], 1):
            out.append({
                "clause": f"C{idx}",
                "target": ps,
                "trigger_terms": list(dict.fromkeys(trig_extra + [a for a in raw_anchors if a != ps.split("::")[-1]][:6])),
                "expected_terms": list(dict.fromkeys(exp_extra + literal_phrases[:4])),
                "has_negative_branch": False,
            })
    elif literal_phrases:
        out.append({
            "clause": "C1",
            "target": literal_phrases[0],
            "trigger_terms": literal_phrases[:4],
            "expected_terms": exp_extra,
            "has_negative_branch": False,
        })
    else:
        out.append({
            "clause": "C1",
            "target": raw_anchors[0] if raw_anchors else "task_target",
            "trigger_terms": list(dict.fromkeys(trig_extra + raw_anchors[1:5])),
            "expected_terms": exp_extra,
            "has_negative_branch": False,
        })
    return out


def analyze_file_all_methods_v46(
    repo: Path,
    rel_path: str,
    prod_slice: dict[str, Any],
    anchors_low: list[str],
    primary_low: list[str],
) -> dict[str, Any] | None:
    """Layer-1 full-file method profiler: analyzes EVERY `def test_*` method in `rel_path`
    with 3-field per-callsite binding BEFORE any view truncation."""
    fpath = repo / rel_path
    if not fpath.is_file():
        return None
    try:
        with tokenize.open(fpath) as stream:
            src = stream.read()
        tree = ast.parse(src)
    except Exception:
        return None

    src_lines = src.splitlines()
    file_imports = extract_file_imports(tree, rel_path)
    full_sigs: list[dict[str, Any]] = prod_slice.get("full_signatures") or []
    sigs_by_call_leaf: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s_rec in full_sigs:
        sigs_by_call_leaf[s_rec["leaf"]].append(s_rec)
        if s_rec["leaf"] == "__init__" and s_rec.get("owner_class"):
            sigs_by_call_leaf[s_rec["owner_class"].split(".")[-1]].append(s_rec)
    prim_terms = [p for p in (primary_low or anchors_low) if len(p) >= 3]

    methods: list[dict[str, Any]] = []
    class_counts: Counter[str] = Counter()
    inherited_bases: set[str] = set()

    def visit(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                for b in node.bases:
                    b_str = repo_graph._dotted_expr(b).split(".")[-1]
                    if b_str and b_str not in {"object", "TestCase", "ABC"}:
                        inherited_bases.add(b_str)
                visit(node.body, (*scope, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decs = [ast.unparse(d) for d in node.decorator_list]
                if not node.name.startswith("test") or any("fixture" in d for d in decs):
                    continue
                if scope:
                    class_counts[".".join(scope)] += 1
                sym = ".".join((*scope, node.name))
                is_param, param_names, param_literals = _extract_parametrize_info(node)
                local_prov = _build_local_var_provenance(node, param_names)
                existing_assertions = summarize_method_assertions(node)

                raises_checked: list[str] = []
                warns_checked: list[str] = []
                unconstrained_mock = False
                callsites_by_target: dict[str, dict[str, Any]] = {}
                called_leaves: set[str] = set()

                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        fn_s = repo_graph._dotted_expr(sub.func).split(".")[-1]
                        if fn_s:
                            called_leaves.add(fn_s)
                        if fn_s in {"raises", "assertRaises", "assertRaisesRegex"}:
                            exc_lbl = repo_graph._dotted_expr(sub.args[0]).split(".")[-1] if sub.args else "Exc"
                            raises_checked.append(exc_lbl)
                        elif fn_s in {"warns", "assertWarns", "assertWarnsRegex", "deprecated_call"}:
                            w_lbl = repo_graph._dotted_expr(sub.args[0]).split(".")[-1] if sub.args else "Warning"
                            warns_checked.append(w_lbl)
                        elif fn_s in {"Mock", "MagicMock", "AsyncMock"}:
                            kws = {kw.arg for kw in sub.keywords if kw.arg}
                            if not (kws & {"spec", "spec_set", "autospec"}):
                                unconstrained_mock = True

                        for sig_rec in sigs_by_call_leaf.get(fn_s, ()):
                            res_state, bind_info = _resolve_call_against_signature(
                                sub, sig_rec, file_imports, local_prov, prod_slice
                            )
                            if res_state in ("NONE", "EXTERNAL"):
                                continue
                            sym_key = sig_rec["symbol"]
                            prev = callsites_by_target.get(sym_key)
                            rank_map = {"RESOLVED": 3, "AMBIGUOUS": 2, "UNRESOLVED": 1}
                            if prev is None or rank_map.get(res_state, 0) > rank_map.get(prev["target_resolution"], 0):
                                callsites_by_target[sym_key] = {
                                    "target_symbol": sym_key,
                                    "call_line": sub.lineno,
                                    "target_resolution": res_state,
                                    "argument_binding": bind_info,
                                }

                start_ln = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                end_ln = node.end_lineno or node.lineno
                node_src = "\n".join(src_lines[max(0, start_ln - 1) : end_ln])
                node_src_low = node_src.lower()
                sym_low = sym.lower()
                sym_name_hits = sum(1 for p in prim_terms if p in sym_low)
                anchor_hits = sum(1 for a in anchors_low if a and a in (sym_low + " " + node_src_low))

                # Determine upgraded caller_role using per-callsite 3-field binding (never whole-method kw_args!)
                resolved_calls = [c for c in callsites_by_target.values() if c["target_resolution"] == "RESOLVED"]
                ambig_calls = [c for c in callsites_by_target.values() if c["target_resolution"] in ("AMBIGUOUS", "UNRESOLVED")]

                if is_param and (resolved_calls or sym_name_hits > 0 or anchor_hits > 0):
                    role = "PARAMETRIZED_CONTRACT_TABLE"
                elif resolved_calls and any(
                    c["argument_binding"].get("has_explicit_nondefault") or c["argument_binding"].get("has_typed_or_param_arg")
                    for c in resolved_calls
                ):
                    role = "RESOLVED_TARGET_CALLER_NONDEFAULT_ARGS"
                elif resolved_calls and any(
                    not c["argument_binding"].get("all_optional_omitted", True)
                    for c in resolved_calls
                ):
                    role = "RESOLVED_TARGET_CALLER_EXPLICIT_ARGS"
                elif sym_name_hits > 0:
                    role = "DIRECT_SYMBOL_OWNER"
                elif ambig_calls:
                    role = "AMBIGUOUS_TARGET_CALLER__INSPECT_SOURCE"
                elif raises_checked or warns_checked:
                    role = "EXCEPTION_OR_WARNING_CONTRACT"
                elif resolved_calls and not ambig_calls and all(
                    c["argument_binding"].get("all_optional_omitted") for c in resolved_calls
                ):
                    role = "CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B"
                else:
                    role = "SIBLING_CANDIDATE"

                methods.append({
                    "id": f"{rel_path}::{sym}",
                    "lines": f"{node.lineno}-{end_ln}",
                    "span": end_ln - start_ln + 1,
                    "caller_role": role,
                    "is_parametrized": is_param,
                    "param_names": param_names[:4],
                    "param_literals": param_literals,
                    "raises": raises_checked[:3],
                    "warns": warns_checked[:3],
                    "existing_assertions": existing_assertions,
                    "unconstrained_mock": unconstrained_mock,
                    "target_callsites": list(callsites_by_target.values()),
                    "local_var_provenance": {
                        k: v.get("callee") or v.get("type_expr") or v["kind"]
                        for k, v in list(local_prov.items())[:12]
                        if v["kind"] in ("call_result", "dict_literal", "parametrize_arg", "annotated_arg")
                    },
                    "sym_name_hits": sym_name_hits,
                    "anchor_hits": anchor_hits,
                    "_called_leaves": sorted(called_leaves),
                    "_src_low": node_src_low,
                })

    visit(tree.body)
    if not methods:
        return None
    n_tot = len(methods)
    n_param = sum(1 for m in methods if m["is_parametrized"])
    if n_tot <= 3:
        idiom = "MODE_B_SINGLE_ENTRY_FILE"
    elif (n_param / n_tot) >= 0.30:
        idiom = "MODE_B_PARAMETRIZED_TABLE_DRIVEN"
    else:
        idiom = "COHESIVE_CLASS_OR_OWNER_METHODS"

    return {
        "path": rel_path,
        "total_tests": n_tot,
        "max_class_methods": max(class_counts.values()) if class_counts else 0,
        "in_place_idiom": idiom,
        "inherited_bases": sorted(inherited_bases)[:6],
        "all_methods": methods,
    }


def build_clause_evidence_pool_v46(
    *,
    clauses: list[dict[str, Any]],
    full_file_profiles: list[dict[str, Any]],
    exact_phrase_hits: list[dict[str, Any]],
    cross_file_bases: list[dict[str, Any]],
    interception_hazards: list[dict[str, Any]],
    marker_hits: list[dict[str, Any]],
    indirect_couplings: list[dict[str, Any]],
    observed_ids: set[str],
    prod_slice: dict[str, Any],
    a_score_dict: dict[str, int] | None = None,
    priority_files: set[str] | None = None,
    explicit_files: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Build complete, un-truncated 4D Target-Trigger-Expected evidence & 2-type gap analysis per clause."""
    file_scores = a_score_dict or {}
    prio_set = priority_files or set()
    exp_set = explicit_files or set()
    phrase_by_id = {e["id"]: e for e in exact_phrase_hits}
    hazard_by_id = {h["test_id"]: h for h in interception_hazards}
    marker_by_id = {m["id"]: m for m in marker_hits}
    coupling_by_id = {ic["id"]: ic for ic in indirect_couplings}

    prod_exc = {e["exception"].lower() for e in (prod_slice.get("raised_exceptions") or []) if e.get("exception")}
    prod_warn = {
        c.lower()
        for w in (prod_slice.get("emitted_warnings") or [])
        for c in (w.get("categories") or [])
        if c
    }

    clause_entries: list[dict[str, Any]] = []
    for cl in clauses:
        cid = cl["clause"]
        tgt = cl["target"]
        tgt_leaf_exact = tgt.split("::")[-1].split(".")[-1] if tgt else ""
        tgt_leaf = tgt_leaf_exact.lower()
        tgt_owner_exact = tgt.split("::")[-1].split(".")[0] if ("::" in tgt and "." in tgt.split("::")[-1]) else ""
        tgt_owner = tgt_owner_exact.lower()
        trig_lows = [t.lower() for t in cl.get("trigger_terms", []) if len(t) >= 2]
        exp_lows = [e.lower() for e in cl.get("expected_terms", []) if len(e) >= 2]

        strong_candidates: list[dict[str, Any]] = []
        weak_counts: Counter[str] = Counter()
        weak_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)

        for fp in full_file_profiles:
            for m in fp["all_methods"]:
                mid = m["id"]
                is_obs = mid in observed_ids
                src_low = m["_src_low"]

                # 1. Target alignment (strictly scoped to THIS clause's target `tgt`; zero cross-clause fallback!)
                tgt_is_file_only = bool(tgt and "::" not in tgt and tgt.endswith(".py"))
                matching_cs = [
                    cs for cs in m["target_callsites"]
                    if (
                        not tgt
                        or (tgt_is_file_only and cs["target_symbol"].startswith(tgt + "::"))
                        or (not tgt_is_file_only and (
                            tgt in cs["target_symbol"]
                            or cs["target_symbol"].lower().endswith("." + tgt_leaf)
                            or cs["target_symbol"].lower().endswith("::" + tgt_leaf)
                        ))
                    )
                ]

                if any(cs["target_resolution"] == "RESOLVED" for cs in matching_cs):
                    t_align = "RESOLVED"
                    best_cs = next(cs for cs in matching_cs if cs["target_resolution"] == "RESOLVED")
                elif any(cs["target_resolution"] == "AMBIGUOUS" for cs in matching_cs):
                    t_align = "AMBIGUOUS"
                    best_cs = next(cs for cs in matching_cs if cs["target_resolution"] == "AMBIGUOUS")
                elif any(cs["target_resolution"] == "UNRESOLVED" for cs in matching_cs):
                    t_align = "UNRESOLVED"
                    best_cs = matching_cs[0]
                elif tgt_leaf_exact and tgt_leaf_exact in m.get("_called_leaves", ()):
                    t_align = "UNRESOLVED"
                    best_cs = None
                elif tgt_owner_exact and tgt_owner_exact in m.get("_called_leaves", ()):
                    t_align = "CONSTRUCTOR_OR_OWNER_ONLY"
                    best_cs = None
                else:
                    t_align = "NONE"
                    best_cs = None

                arg_bind = best_cs["argument_binding"] if best_cs else {"mode": "NO_DIRECT_TARGET_CALL", "params": {}}

                # 2. Trigger alignment
                prov_blob = " ".join(f"{k}:{v}" for k, v in m["local_var_provenance"].items()).lower()
                param_blob = " ".join(m["param_names"] + m["param_literals"]).lower()
                trig_hits = [
                    tr for tr in trig_lows
                    if tr in prov_blob or tr in param_blob or tr in src_low
                ]
                if t_align == "RESOLVED":
                    if trig_lows:
                        if len(trig_hits) == len(trig_lows):
                            tr_align = "FULL"
                        elif trig_hits or arg_bind.get("has_typed_or_param_arg") or arg_bind.get("has_explicit_nondefault"):
                            tr_align = "PARTIAL"
                        elif arg_bind.get("mode") == "UNPACKED_UNKNOWN":
                            tr_align = "UNKNOWN"
                        else:
                            tr_align = "NONE"
                    else:
                        tr_align = (
                            "FULL"
                            if (arg_bind.get("has_explicit_nondefault") or arg_bind.get("has_typed_or_param_arg") or m["is_parametrized"])
                            else ("UNKNOWN" if arg_bind.get("mode") == "UNPACKED_UNKNOWN" else "PARTIAL")
                        )
                elif t_align in ("AMBIGUOUS", "UNRESOLVED"):
                    tr_align = "PARTIAL" if trig_hits else "UNKNOWN"
                else:
                    tr_align = "NONE"

                # 3. Expected alignment & candidate gaps
                assert_blob = " ".join(m["existing_assertions"]).lower()
                cand_gaps: list[str] = []
                if exp_lows:
                    exp_hits = [e for e in exp_lows if e in assert_blob]
                    if len(exp_hits) == len(exp_lows):
                        exp_align = "ALREADY_ASSERTED"
                    elif exp_hits:
                        exp_align = "PARTIALLY_ASSERTED"
                        cand_gaps.append("MISSING_EXPECTED_ASSERTION")
                    else:
                        exp_align = "NOT_ASSERTED"
                        cand_gaps.append("MISSING_EXPECTED_ASSERTION")
                else:
                    # Check if production slice raises/warns something this test does not assert
                    if (prod_exc and not m["raises"]) or (prod_warn and not m["warns"]):
                        exp_align = "NOT_ASSERTED"
                        cand_gaps.append("MISSING_EXPECTED_EXCEPTION_OR_WARNING_ASSERTION")
                    elif not m["existing_assertions"]:
                        exp_align = "NOT_ASSERTED"
                        cand_gaps.append("MISSING_EXPECTED_ASSERTION")
                    else:
                        exp_align = "UNKNOWN"

                if tr_align in ("PARTIAL", "NONE") and t_align in ("RESOLVED", "AMBIGUOUS", "CONSTRUCTOR_OR_OWNER_ONLY"):
                    cand_gaps.append("MISSING_TRIGGER_CONFIGURATION")

                eph = phrase_by_id.get(mid)
                haz = hazard_by_id.get(mid)
                mk = marker_by_id.get(mid)
                coup = coupling_by_id.get(mid)

                is_strong = (
                    is_obs
                    or t_align in ("RESOLVED", "AMBIGUOUS")
                    or (t_align == "UNRESOLVED" and (m["sym_name_hits"] > 0 or bool(trig_hits)))
                    or (t_align == "CONSTRUCTOR_OR_OWNER_ONLY" and m["sym_name_hits"] > 0)
                    or eph is not None
                    or haz is not None
                )
                if not is_strong:
                    if mk is not None:
                        weak_counts["marker_only"] += 1
                        weak_buckets["marker_only"].append({"id": mid, "lines": m["lines"], "detail": mk.get("decorator_or_guard", "")})
                    elif coup is not None:
                        weak_counts["indirect_coupling_only"] += 1
                        weak_buckets["indirect_coupling_only"].append({"id": mid, "lines": m["lines"], "detail": coup.get("kind", "")})
                    elif m["anchor_hits"] > 0:
                        weak_counts["name_or_lexical_only"] += 1
                        weak_buckets["name_or_lexical_only"].append({"id": mid, "lines": m["lines"], "caller_role": m["caller_role"]})
                    continue

                file_rel = fp["path"]
                f_score = file_scores.get(file_rel, 0)
                in_exp_file = int(file_rel in exp_set)
                rank_tuple = (
                    int(is_obs),
                    int(eph is not None and eph.get("min_repo_df", 99) <= 8),
                    int(haz is not None),
                    in_exp_file,
                    int(t_align == "RESOLVED"),
                    int(file_rel in prio_set and f_score > 0),
                    f_score // 10,
                    {"RESOLVED": 4, "AMBIGUOUS": 3, "UNRESOLVED": 2, "CONSTRUCTOR_OR_OWNER_ONLY": 1}.get(t_align, 0),
                    int(m["sym_name_hits"] > 0),
                    int(bool(m["raises"] or m["warns"])),
                    {"FULL": 4, "PARTIAL": 3, "UNKNOWN": 2, "NONE": 1}.get(tr_align, 0),
                    int(eph is not None),
                    f_score,
                    int(m["is_parametrized"]),
                    m["sym_name_hits"],
                    m["anchor_hits"],
                )
                rec: dict[str, Any] = {
                    "id": mid,
                    "lines": m["lines"],
                    "caller_role": m["caller_role"],
                    "target_alignment": t_align,
                    "argument_binding": {
                        "mode": arg_bind.get("mode", "UNKNOWN"),
                        **(
                            {
                                "params": {
                                    pk: pv.get("state") + ("" if pv.get("matches_base_default") is not False else ":NON_DEFAULT")
                                    for pk, pv in list((arg_bind.get("params") or {}).items())[:8]
                                }
                            }
                            if arg_bind.get("params")
                            else {}
                        ),
                    },
                    "trigger_alignment": tr_align,
                    "expected_alignment": exp_align,
                    "existing_assertions": m["existing_assertions"][:4],
                    "candidate_gaps": cand_gaps,
                    "_rank": rank_tuple,
                }
                if is_obs:
                    rec["observed_by_agent"] = True
                if m["local_var_provenance"]:
                    rec["local_provenance"] = m["local_var_provenance"]
                if eph is not None:
                    rec["exact_phrase_match"] = eph["matched_phrases"]
                if haz is not None:
                    rec["interception_hazard"] = haz["intercepted_target"]
                strong_candidates.append(rec)

        # Also include cross-file Base* suite methods not physically in child files
        seen_strong = {c["id"] for c in strong_candidates}
        for cfb in cross_file_bases[:5]:
            for btid in cfb.get("top_valid_base_test_ids", [])[:4]:
                if btid not in seen_strong:
                    seen_strong.add(btid)
                    strong_candidates.append({
                        "id": btid,
                        "lines": "inherited_base_suite",
                        "caller_role": "CROSS_FILE_BASE_SUITE_OWNER",
                        "target_alignment": "AMBIGUOUS",
                        "argument_binding": {"mode": "INHERITED_VIA_SUBCLASS"},
                        "trigger_alignment": "UNKNOWN",
                        "expected_alignment": "UNKNOWN",
                        "existing_assertions": [],
                        "candidate_gaps": ["INSPECT_BASE_METHOD_BODY_FOR_MODE_A_OR_MODE_B"],
                        "inherited_by_child": cfb["child_class"],
                        "_rank": (0, 0, 0, 0, 0, 1, 2, 3, 1, 0, 2, 0, 20, 0, 1, 1),
                    })

        strong_candidates.sort(key=lambda r: tuple(-x for x in r["_rank"]) + (r["id"],))
        for r in strong_candidates:
            r.pop("_rank", None)
        strong_candidates = _diversify_by_file_preserve_top(strong_candidates)

        # 2-Type Clause Gap Classification (Discovery Gap vs Mode-B Expansion Gap)
        exec_owners = [
            c for c in strong_candidates
            if c["target_alignment"] in ("RESOLVED", "AMBIGUOUS")
            and (c["trigger_alignment"] in ("FULL", "PARTIAL", "UNKNOWN") or c["caller_role"] in ("DIRECT_SYMBOL_OWNER", "PARAMETRIZED_CONTRACT_TABLE"))
        ]
        phrase_owners = [c for c in strong_candidates if c.get("exact_phrase_match")]

        if not exec_owners and not phrase_owners:
            gap_type = "DISCOVERY_GAP"
            gap_code = "NO_TARGET_OR_TRIGGER_EXECUTION_FOUND"
            action = "CONTINUE_TARGETED_SEARCH_FOR_TARGET_AND_TRIGGER"
        else:
            primary_pool = exec_owners or phrase_owners
            if any(c["expected_alignment"] in ("NOT_ASSERTED", "PARTIALLY_ASSERTED", "UNKNOWN") or c["trigger_alignment"] == "PARTIAL" for c in primary_pool):
                gap_type = "EXPANSION_GAP"
                gap_code = "EXISTING_OWNER_LACKS_TRIGGER_CONFIG_OR_EXPECTED_ASSERTION"
                action = "EVALUATE_MODE_B_IN_PLACE_EXPANSION_OR_MODE_A_CONFLICT"
            else:
                gap_type = "COVERED_CHECK_CONFLICT"
                gap_code = "EXISTING_ASSERTIONS_PRESENT_VERIFY_COMPATIBILITY"
                action = "VERIFY_WHETHER_EXISTING_ASSERTIONS_CONFLICT_OR_NEED_EXTENSION"

        clause_entries.append({
            "clause": cid,
            "target": tgt,
            "trigger_terms": cl.get("trigger_terms", []),
            "expected_terms": cl.get("expected_terms", []),
            "clause_gap_type": gap_type,
            "clause_gap_code": gap_code,
            "recommended_action": action,
            "strong_total": len(strong_candidates),
            "strong_candidates": strong_candidates,
            "weak_hits": dict(weak_counts),
            "_weak_buckets": dict(weak_buckets),
        })
    return clause_entries


def detect_homologous_peer_modules(repo: Path, prod_symbols: list[str]) -> dict[str, Any] | None:
    """Detect structural peer modules in the same package directory (Tier-1 shared base+hook,
    Tier-2 shared public method interface, Tier-3 weak directory-only count)."""
    prod_files: list[Path] = []
    for raw in prod_symbols:
        rel = raw.split("::", 1)[0].strip().lstrip("/")
        fp = repo / rel
        if fp.is_file() and fp not in prod_files:
            prod_files.append(fp)
    if not prod_files:
        return None

    pkg_dir = prod_files[0].parent
    if not pkg_dir.is_dir():
        return None
    siblings = sorted(
        p for p in pkg_dir.glob("*.py")
        if p.name != "__init__.py" and not p.name.startswith("test_")
    )
    if len(siblings) <= 1 or len(siblings) > 40:
        return None

    # Parse base classes and defined method names of the anchor production file(s)
    anchor_bases: set[str] = set()
    anchor_methods: set[str] = set()
    anchor_class_names: set[str] = set()
    anchor_rels = {p.relative_to(repo).as_posix() for p in prod_files}

    def _parse_classes(py_file: Path) -> tuple[set[str], set[str], set[str]]:
        bases: set[str] = set()
        meths: set[str] = set()
        cnames: set[str] = set()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            return bases, meths, cnames
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                cnames.add(node.name)
                for b in node.bases:
                    bs = repo_graph._dotted_expr(b).rsplit(".", 1)[-1]
                    if bs and bs not in {"object", "ABC"}:
                        bases.add(bs)
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and not sub.name.startswith("__"):
                        meths.add(sub.name)
        return bases, meths, cnames

    for pf in prod_files:
        b_set, m_set, c_set = _parse_classes(pf)
        anchor_bases |= b_set
        anchor_methods |= m_set
        anchor_class_names |= c_set

    shared_lineage = anchor_bases | anchor_class_names
    tier1_shared_base_hook: list[dict[str, Any]] = []
    tier2_shared_interface: list[dict[str, Any]] = []
    tier3_dir_only_count = 0

    for sib in siblings:
        s_rel = sib.relative_to(repo).as_posix()
        if s_rel in anchor_rels:
            continue
        sb, sm, _ = _parse_classes(sib)
        common_bases = sorted(sb & shared_lineage)
        common_hooks = sorted(sm & anchor_methods)
        if common_bases and common_hooks:
            tier1_shared_base_hook.append({
                "module": s_rel,
                "shared_bases": common_bases[:3],
                "overridden_shared_hooks": common_hooks[:5],
            })
        elif len(common_hooks) >= 2:
            tier2_shared_interface.append({
                "module": s_rel,
                "shared_methods": common_hooks[:5],
            })
        else:
            tier3_dir_only_count += 1

    if not tier1_shared_base_hook and not tier2_shared_interface:
        return None
    return {
        "package_dir": pkg_dir.relative_to(repo).as_posix(),
        "tier1_shared_base_and_hook_override": tier1_shared_base_hook[:10],
        "tier2_shared_public_interface": tier2_shared_interface[:8],
        "tier3_weak_same_dir_only_count": tier3_dir_only_count,
    }


def _compact_page1_candidate(c: dict[str, Any]) -> dict[str, Any]:
    """Compact Page-1 summary (~190 B vs ~600 B) preserving all 4D alignment signals while maximizing Page-1 recall;
    full per-param & provenance details remain in `/tmp/compiled_spec_card.json` via `fv.py show-card`."""
    ab = c.get("argument_binding") or {}
    ab_compact: dict[str, Any] = {"mode": ab.get("mode", "UNKNOWN")}
    if ab.get("params"):
        ab_compact["params"] = dict(list(ab["params"].items())[:4])
    out: dict[str, Any] = {
        "id": c["id"],
        "lines": c["lines"],
        "caller_role": c["caller_role"],
        "target_alignment": c["target_alignment"],
        "argument_binding": ab_compact,
        "trigger_alignment": c["trigger_alignment"],
        "expected_alignment": c["expected_alignment"],
    }
    if c.get("existing_assertions"):
        out["existing_assertions"] = [a[:48] for a in c["existing_assertions"][:2]]
    if c.get("candidate_gaps"):
        out["candidate_gaps"] = c["candidate_gaps"][:2]
    if c.get("exact_phrase_match"):
        out["exact_phrase_match"] = c["exact_phrase_match"][:2]
    if c.get("interception_hazard"):
        out["interception_hazard"] = c["interception_hazard"]
    if c.get("observed_by_agent"):
        out["observed_by_agent"] = True
    return out


def _diversify_by_file_preserve_top(cands: list[dict[str, Any]], per_file_pass1: int = 2) -> list[dict[str, Any]]:
    """Keep top-2 methods per test file in pass 1 before showing 3rd+ siblings from the same file,
    preventing a single large test file from monopolizing Page 1."""
    pass1: list[dict[str, Any]] = []
    pass2: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    for c in cands:
        f_rel = c["id"].split("::", 1)[0]
        counts[f_rel] += 1
        if counts[f_rel] <= per_file_pass1:
            pass1.append(c)
        else:
            pass2.append(c)
    return pass1 + pass2


def render_paginated_v46b_card_view(full_card: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Layer-3 budgeted view: preserves every clause, diversifies across files, and paginates
    `strong_candidates` with explicit `total / shown / truncated / next_cursor`."""
    per_clause_quotas = (12, 9, 7, 5, 4, 3, 2, 1)
    clauses_full = full_card.get("clauses") or []
    raw_ps = full_card.get("prod_ast_slice") or {}
    compact_ps = {
        "signatures": (raw_ps.get("signatures") or [])[:6],
        "raised_exceptions": (raw_ps.get("raised_exceptions") or [])[:4],
        "emitted_warnings": (raw_ps.get("emitted_warnings") or [])[:3],
        "dotted_modules": (raw_ps.get("dotted_modules") or [])[:6],
    }
    best_view: dict[str, Any] = {}

    for quota in per_clause_quotas:
        clauses_view = []
        seen_across_clauses: set[str] = set()
        for cl in clauses_full:
            sc_all = cl.get("strong_candidates") or []
            # Avoid repeating identical candidate IDs across multi-clause Page-1 summaries when alternatives exist
            unique_first = [c for c in sc_all if c["id"] not in seen_across_clauses]
            dups_later = [c for c in sc_all if c["id"] in seen_across_clauses]
            ordered = unique_first + dups_later
            shown_raw = ordered[:quota]
            for sr in shown_raw:
                seen_across_clauses.add(sr["id"])
            shown = [_compact_page1_candidate(c) for c in shown_raw]
            trunc = max(0, len(sc_all) - len(shown))
            clauses_view.append({
                "clause": cl["clause"],
                "target": cl["target"],
                "trigger_terms": cl["trigger_terms"][:5],
                "expected_terms": cl["expected_terms"][:4],
                "clause_gap_type": cl["clause_gap_type"],
                "clause_gap_code": cl["clause_gap_code"],
                "recommended_action": cl["recommended_action"],
                "pagination": {
                    "total": len(sc_all),
                    "shown": len(shown),
                    "truncated": trunc,
                    "next_cursor": f"{cl['clause']}:offset={len(shown)}" if trunc > 0 else None,
                },
                "strong_candidates": shown,
                "weak_hits": cl["weak_hits"],
            })
        candidate_view: dict[str, Any] = {
            "schema": CLAUSE_CARD_SCHEMA_B,
            "version": full_card.get("version"),
            "ok": True,
            "stage1_route": full_card.get("stage1_route"),
            "prod_ast_slice": compact_ps,
            "repo_gates": full_card.get("repo_gates"),
            "clauses": clauses_view,
            "cross_file_base_suites": (full_card.get("cross_file_base_suites") or [])[:3],
            "interception_hazards": (full_card.get("interception_hazards") or [])[:3],
            "marker_and_version_guards": (full_card.get("marker_and_version_guards") or [])[:4],
            "indirect_couplings": (full_card.get("indirect_couplings") or [])[:4],
            "peer_module_relations": full_card.get("peer_module_relations"),
            "saved_card_path": full_card.get("saved_card_path"),
            "pagination_hint": "Use `python3 /run/fv-tools/fv.py show-card --card /tmp/compiled_spec_card.json --cursor <NEXT_CURSOR>` (or `--expand-weak <kind>`) to inspect truncated items.",
            "elapsed_ms": full_card.get("elapsed_ms"),
        }
        best_view = candidate_view
        if len(json.dumps(candidate_view, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= max_bytes:
            return best_view

    # Guaranteed sub-cap fallback when auxiliary sections (base suites / hazards / peer modules / gates) are large
    pr_raw = best_view.get("peer_module_relations")
    if isinstance(pr_raw, dict):
        best_view["peer_module_relations"] = {
            "package_dir": pr_raw.get("package_dir"),
            "tier1_modules": [m["module"] for m in (pr_raw.get("tier1_shared_base_and_hook_override") or [])[:5]],
            "tier2_modules": [m["module"] for m in (pr_raw.get("tier2_shared_public_interface") or [])[:4]],
        }
    best_view["cross_file_base_suites"] = [
        {"child_class": x.get("child_class"), "base_file": x.get("base_file"), "top_valid_base_test_ids": (x.get("top_valid_base_test_ids") or [])[:2]}
        for x in (best_view.get("cross_file_base_suites") or [])[:2]
    ]
    best_view["interception_hazards"] = (best_view.get("interception_hazards") or [])[:2]
    best_view["marker_and_version_guards"] = (best_view.get("marker_and_version_guards") or [])[:2]
    best_view["indirect_couplings"] = (best_view.get("indirect_couplings") or [])[:2]
    if len(json.dumps(best_view, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > max_bytes:
        best_view["repo_gates"] = {
            k: v for k, v in (best_view.get("repo_gates") or {}).items()
            if k in ("filterwarnings_error", "xfail_strict", "mypy_configured")
        }
        best_view["prod_ast_slice"] = {"signatures": (compact_ps.get("signatures") or [])[:3]}
    return best_view


def query_saved_spec_card(
    card_path: Path,
    *,
    clause_id: str | None = None,
    cursor: str | None = None,
    expand_weak: str | None = None,
    offset: int = 0,
    limit: int = 10,
) -> dict[str, Any]:
    """Paginate `strong_candidates` or expand `weak_hits` from a saved `/tmp/compiled_spec_card.json`."""
    if not card_path.is_file():
        return {"ok": False, "error": f"CARD_NOT_FOUND: {card_path}"}
    doc = json.loads(card_path.read_text(encoding="utf-8"))
    if cursor and ":offset=" in cursor:
        c_part, off_part = cursor.split(":offset=", 1)
        clause_id = clause_id or c_part.strip()
        try:
            offset = int(off_part.strip())
        except ValueError:
            offset = 0

    clauses = doc.get("clauses") or []
    target_cl = next((c for c in clauses if c.get("clause") == clause_id), clauses[0] if clauses else None)
    if target_cl is None:
        return {"ok": False, "error": f"CLAUSE_NOT_FOUND: {clause_id}"}

    cid = target_cl["clause"]
    if expand_weak:
        wb = (target_cl.get("_weak_buckets") or {}).get(expand_weak, [])
        sl = wb[offset : offset + limit]
        rem = max(0, len(wb) - (offset + len(sl)))
        return {
            "ok": True,
            "clause": cid,
            "weak_category": expand_weak,
            "total": len(wb),
            "offset": offset,
            "shown": len(sl),
            "truncated": rem,
            "next_offset": (offset + len(sl)) if rem > 0 else None,
            "items": sl,
        }

    sc_all = target_cl.get("strong_candidates") or []
    sl = sc_all[offset : offset + limit]
    rem = max(0, len(sc_all) - (offset + len(sl)))
    return {
        "ok": True,
        "clause": cid,
        "target": target_cl.get("target"),
        "clause_gap_type": target_cl.get("clause_gap_type"),
        "total": len(sc_all),
        "offset": offset,
        "shown": len(sl),
        "truncated": rem,
        "next_cursor": f"{cid}:offset={offset + len(sl)}" if rem > 0 else None,
        "items": sl,
    }


def check_clause_review_completion(
    spec_card: dict[str, Any],
    raw_draft_doc: dict[str, Any],
    clause_reviews_override: dict[str, Any] | None,
    selected_ids: set[str],
) -> tuple[list[dict[str, str]], list[str]]:
    """Verify per-clause completion state machine (`SELECTED | NO_METHOD_EDIT | UNRESOLVED_AFTER_REVIEW | NOT_REVIEWED`).
    Works on BOTH empty and non-empty drafts!"""
    reviews = clause_reviews_override if isinstance(clause_reviews_override, dict) else raw_draft_doc.get("clause_reviews")
    if not isinstance(reviews, dict):
        reviews = {}

    declared_clauses = spec_card.get("clauses") or []
    not_reviewed: list[dict[str, str]] = []
    inconsistencies: list[str] = []

    for cl in declared_clauses:
        cid = str(cl.get("clause", "")).strip()
        if not cid:
            continue
        entry = reviews.get(cid)
        if isinstance(entry, str):
            st = entry.strip().upper()
        elif isinstance(entry, dict):
            st = str(entry.get("status", "NOT_REVIEWED")).strip().upper()
        else:
            st = "NOT_REVIEWED"

        if st not in ALL_CLAUSE_REVIEW_STATES or st == "NOT_REVIEWED":
            not_reviewed.append({
                "clause": cid,
                "target": str(cl.get("target", "")),
                "clause_gap_type": str(cl.get("clause_gap_type", "")),
                "status": "NOT_REVIEWED",
            })
        elif st == "SELECTED" and not selected_ids:
            inconsistencies.append(f"Clause {cid} marked SELECTED but draft candidates list is empty.")

    return not_reviewed, inconsistencies


def check_selected_recorded_in_decisions(decisions_dir: Path | None, selected_ids: set[str]) -> list[str]:
    """Verify every selected test ID in `draft.json` was persisted as `state='selected'` in `candidate-decisions.json`."""
    if decisions_dir is None or not selected_ids:
        return []
    store = decisions_dir / ".detect-progress/candidate-decisions.json"
    if not store.is_file():
        return sorted(selected_ids)
    try:
        doc = json.loads(store.read_text(encoding="utf-8"))
        records = doc.get("records") or {}
    except Exception:
        return sorted(selected_ids)
    missing: list[str] = []
    for tid in sorted(selected_ids):
        rec_wrap = records.get(tid)
        rec = rec_wrap.get("record") if isinstance(rec_wrap, dict) else None
        if not isinstance(rec, dict) or rec.get("state") != "selected":
            missing.append(tid)
    return missing
