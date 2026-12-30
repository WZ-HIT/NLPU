"""Bounded 1-4 hop production call-chain & test-helper/fixture/CLI indirect call bridge (Plan C Tier-1).

Strictly reads only the pre-task `base` repository source tree (`RepoSourceIndex`) and
public task clues (`TaskClues` / `BaseProdImplicitSpec`). Never imports or executes repository
code, never reads target diffs or gold labels, and contains zero repository-specific literals.

Bridges two complementary static call gaps:
1. Production-side upward 1-4 hop call chains (`public_entry -> ... -> internal_target`),
   including template-method base/subclass MRO hooks (`Base.pub_method -> self._hook`).
2. Test-side indirect invocations:
   - 1-2 hop test helpers, `setUp`/`setUpClass`, and inherited base test-class helpers;
   - `@pytest.fixture` / `conftest.py` factory callees bound to test parameters;
   - CLI subcommand string dispatch (`call_command('subcmd')`, `runner.invoke(..., ['subcmd'])`);
   - Functional exception assertions (`self.assertRaises(Exc, callable_fn, ...)`).
"""
from __future__ import annotations

import ast
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from pathlib import Path
import re
from typing import Any
import warnings

from .implicit_constraints import (
    BaseProdImplicitSpec,
    _GENERIC_PATH_PARTS,
    _parse_prod_file_deep_contracts,
    extract_base_prod_implicit_spec,
    is_noise_symbol_token,
)
from .source_index import PORTABLE_TEST_RE, RepoSourceIndex, dotted_expr
from .task_clues import TaskClues, extract_task_clues

INDIRECT_BRIDGE_VERSION = "v54-indirect-call-bridge-v1.0"

_UBIQUITOUS_METHOD_LEAVES: frozenset[str] = frozenset({
    "get", "set", " copy", "copy", "update", "pop", "items", "keys", "values",
    "clear", "add", "remove", "append", "extend", "open", "close", "read",
    "write", "format", "join", "split", "strip", "lower", "upper", "replace",
    "__init__", "__repr__", "__str__", "__len__", "__iter__", "__eq__",
    "debug", "info", "warning", "error", "critical", "log", "main", "run",
})

_CLI_RUNNER_CALL_LEAVES: frozenset[str] = frozenset({
    "call_command",
    "invoke",
    "run_command",
    "execute_from_command_line",
    "run_cli",
    "execute",
})

_SUBCMD_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]{2,32}$")

# Cache test-side indirect reachability by `index.tree_sha256`
_TREE_TEST_INDIRECT_CACHE: dict[str, dict[str, Any]] = {}


@dataclass
class IndirectCallHit:
    test_id: str
    target_symbol: str
    entrypoint_symbol: str
    prod_hops: int
    test_hops: int
    bridge_kind: str
    chain_summary: str
    indirect_score: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_fixture_callees_from_file(repo_root: Path, rel_path: str) -> dict[str, set[str]]:
    """Parse `conftest.py` or test file once to map fixture function name -> called leaves."""
    fp = repo_root / rel_path
    if not fp.is_file():
        return {}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return {}

    out: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_fx = any(
                "fixture" in dotted_expr(d.func if isinstance(d, ast.Call) else d).lower()
                for d in node.decorator_list
            )
            if not is_fx:
                continue
            lvs: set[str] = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    lf = dotted_expr(sub.func).rsplit(".", 1)[-1]
                    if lf and len(lf) >= 3:
                        lvs.add(lf.lower())
            if lvs:
                out[node.name] = lvs
    return out


def _extract_functional_assert_raises_targets(repo_root: Path, rel_path: str) -> dict[str, set[str]]:
    """Recover callable arguments passed as `self.assertRaises(Exc, target_fn, ...)` or `pytest.raises(Exc, target_fn)`."""
    fp = repo_root / rel_path
    if not fp.is_file():
        return {}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return {}

    per_tid: dict[str, set[str]] = {}

    def walk_body(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                walk_body(node.body, (*scope, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                q_fn = ".".join((*scope, node.name))
                tid = f"{rel_path}::{q_fn}"
                extra: set[str] = set()
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        lf = dotted_expr(sub.func).rsplit(".", 1)[-1]
                        if lf in {"assertRaises", "assertRaisesRegex", "assertWarns", "raises", "warns"}:
                            min_arg_idx = 2 if lf == "assertRaisesRegex" else 1
                            if len(sub.args) > min_arg_idx:
                                fn_arg = sub.args[min_arg_idx]
                                fn_lf = dotted_expr(fn_arg).rsplit(".", 1)[-1]
                                if fn_lf and len(fn_lf) >= 3:
                                    extra.add(fn_lf.lower())
                if extra:
                    per_tid[tid] = extra

    walk_body(tree.body)
    return per_tid


def build_or_get_tree_test_indirect_index(index: RepoSourceIndex) -> dict[str, Any]:
    """Build per-tree inverted maps for 1-2 hop test helpers, base-class `setUp`, fixtures, and CLI commands."""
    cached = _TREE_TEST_INDIRECT_CACHE.get(index.tree_sha256)
    if cached is not None:
        return cached

    # 1. Index all helper functions & test classes globally across test files for base-class MRO lookup
    helpers_by_class: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for rel_p, tf in index.test_files.items():
        for h_key, h_rec in (tf.get("helpers") or {}).items():
            c_lvs = {str(x).lower() for x in (h_rec.get("called_leaves") or []) if len(str(x)) >= 3}
            if "." in h_key:
                cls_nm, m_nm = h_key.rsplit(".", 1)
                helpers_by_class[cls_nm][m_nm].update(c_lvs)

    # 2. Index conftest fixture callees once per conftest file
    conftest_fx_callees: dict[str, dict[str, set[str]]] = {}
    for cf_rel in index.conftest_files:
        conftest_fx_callees[cf_rel] = _extract_fixture_callees_from_file(index.repo_root, cf_rel)

    helper_1hop_tests_by_leaf: dict[str, list[str]] = defaultdict(list)
    helper_2hop_tests_by_leaf: dict[str, list[str]] = defaultdict(list)
    fixture_tests_by_leaf: dict[str, list[str]] = defaultdict(list)
    cli_tests_by_subcmd: dict[str, list[str]] = defaultdict(list)
    func_raises_checked_files: dict[str, dict[str, set[str]]] = {}

    for tid, t_rec in index.tests_by_id.items():
        rel_p = str(t_rec.get("rel_path") or "")
        cls_nm = str(t_rec.get("class_name") or "")
        bases = [str(b).rsplit(".", 1)[-1] for b in (t_rec.get("base_classes") or []) if b]
        direct_lvs = {str(x) for x in (t_rec.get("called_leaves") or [])}
        direct_low = {x.lower() for x in direct_lvs}

        tf = index.test_files.get(rel_p) or {}
        local_helpers = tf.get("helpers") or {}

        # Functional assertRaises(Exc, target_fn, ...) check when test calls assertRaises/raises
        if direct_lvs & {"assertRaises", "assertRaisesRegex", "assertWarns", "raises", "warns"}:
            if rel_p not in func_raises_checked_files:
                func_raises_checked_files[rel_p] = _extract_functional_assert_raises_targets(index.repo_root, rel_p)
            for fn_lf in func_raises_checked_files[rel_p].get(tid) or ():
                if fn_lf not in direct_low:
                    helper_1hop_tests_by_leaf[fn_lf].append(tid)

        # Collect 1-hop helper & setUp/setUpClass callees (same class, base classes, or module helpers)
        hop1_helper_records: list[set[str]] = []
        for setup_nm in ("setUp", "setUpClass", "asyncSetUp"):
            if cls_nm and f"{cls_nm}.{setup_nm}" in local_helpers:
                hop1_helper_records.append(
                    {str(x) for x in (local_helpers[f"{cls_nm}.{setup_nm}"].get("called_leaves") or [])}
                )
            for b_nm in bases:
                if setup_nm in helpers_by_class.get(b_nm, {}):
                    hop1_helper_records.append(set(helpers_by_class[b_nm][setup_nm]))

        for lf in direct_lvs:
            h_rec = local_helpers.get(lf) or (local_helpers.get(f"{cls_nm}.{lf}") if cls_nm else None)
            if h_rec:
                hop1_helper_records.append({str(x) for x in (h_rec.get("called_leaves") or [])})
            else:
                for b_nm in bases:
                    if lf in helpers_by_class.get(b_nm, {}):
                        hop1_helper_records.append(set(helpers_by_class[b_nm][lf]))

        hop1_union: set[str] = set()
        for s_lvs in hop1_helper_records:
            hop1_union.update(s_lvs)

        hop1_low = {x.lower() for x in hop1_union if len(x) >= 3} - direct_low
        for h1_lf in hop1_low:
            helper_1hop_tests_by_leaf[h1_lf].append(tid)

        # 2-hop helper penetration (`test -> helper1 -> helper2 -> target`)
        hop2_low: set[str] = set()
        for mid_h in hop1_union:
            h2_rec = local_helpers.get(mid_h) or (local_helpers.get(f"{cls_nm}.{mid_h}") if cls_nm else None)
            if h2_rec:
                for x2 in h2_rec.get("called_leaves") or []:
                    if len(str(x2)) >= 3:
                        hop2_low.add(str(x2).lower())
            for b_nm in bases:
                hop2_low.update(helpers_by_class.get(b_nm, {}).get(mid_h.lower(), set()))
                hop2_low.update(helpers_by_class.get(b_nm, {}).get(mid_h, set()))
        for h2_lf in (hop2_low - direct_low - hop1_low):
            helper_2hop_tests_by_leaf[h2_lf].append(tid)

        # Fixture factory penetration (`conftest.py` chain along directory hierarchy)
        fx_names = [str(a) for a in (t_rec.get("arg_names") or [])] + [
            str(u) for u in (t_rec.get("direct_usefixtures") or [])
        ]
        if fx_names:
            fx_lvs: set[str] = set()
            parts = Path(rel_p).parts[:-1]
            anc_conftests = ["conftest.py"] + [
                str(Path(*parts[:i]) / "conftest.py") for i in range(1, len(parts) + 1)
            ]
            for fx_n in fx_names:
                for cf_p in reversed(anc_conftests):
                    cf_map = conftest_fx_callees.get(cf_p)
                    if cf_map and fx_n in cf_map:
                        fx_lvs.update(cf_map[fx_n])
                        break
            for flf in (fx_lvs - direct_low - hop1_low):
                fixture_tests_by_leaf[flf].append(tid)

        # CLI / subcommand string dispatch penetration (`call_command('migrate')`, `runner.invoke(cli, ['install'])`)
        if direct_low & _CLI_RUNNER_CALL_LEAVES:
            for s_lit in t_rec.get("str_samples") or []:
                for tok in str(s_lit).strip().split()[:2]:
                    clean_tok = tok.strip().lstrip("-").lower().replace("-", "_")
                    if _SUBCMD_TOKEN_RE.match(clean_tok):
                        cli_tests_by_subcmd[clean_tok].append(tid)

    res = {
        "helper_1hop": {k: sorted(set(v)) for k, v in helper_1hop_tests_by_leaf.items()},
        "helper_2hop": {k: sorted(set(v)) for k, v in helper_2hop_tests_by_leaf.items()},
        "fixture_1hop": {k: sorted(set(v)) for k, v in fixture_tests_by_leaf.items()},
        "cli_subcmd": {k: sorted(set(v)) for k, v in cli_tests_by_subcmd.items()},
    }
    if len(_TREE_TEST_INDIRECT_CACHE) < 64:
        _TREE_TEST_INDIRECT_CACHE[index.tree_sha256] = res
    return res


def trace_upward_prod_entrypoints(
    index: RepoSourceIndex,
    *,
    seed_prod_files: list[str],
    seed_target_leaves: set[str],
    max_hops: int = 4,
    max_scan_files: int = 28,
) -> dict[str, dict[str, Any]]:
    """Trace upward 1..4 hops in production AST (`entry_fn -> ... -> seed_target`) across package neighborhood."""
    if not seed_prod_files and not seed_target_leaves:
        return {}

    # Select bounded neighborhood of production files to build reverse call graph
    seed_dirs = {str(Path(rf).parent) for rf in seed_prod_files}
    parent_dirs = {str(Path(d).parent) for d in seed_dirs if d not in ("", ".")}
    seed_stems = {Path(rf).stem.lower().lstrip("_") for rf in seed_prod_files if len(Path(rf).stem.lstrip("_")) >= 3}

    cand_prod_files: list[str] = list(dict.fromkeys(seed_prod_files))
    all_prod_files = [
        rf for rf in index.file_hashes
        if rf.endswith(".py") and Path(rf).name != "conftest.py" and not PORTABLE_TEST_RE.search(rf)
    ]

    # Priority 1: Same-directory sibling production files
    for rf in all_prod_files:
        if rf not in cand_prod_files and str(Path(rf).parent) in seed_dirs:
            cand_prod_files.append(rf)
            if len(cand_prod_files) >= max_scan_files:
                break

    # Priority 2: Parent/sub-package or command/facade files re-exporting or matching seed module stems
    if len(cand_prod_files) < max_scan_files:
        for rf in all_prod_files:
            if rf in cand_prod_files:
                continue
            p_dir = str(Path(rf).parent)
            r_low = rf.lower()
            if p_dir in parent_dirs or any(d != "." and r_low.startswith(d.lower() + "/") for d in seed_dirs):
                cand_prod_files.append(rf)
            elif seed_stems and ("commands/" in r_low or "cli/" in r_low or "views/" in r_low) and any(st in r_low for st in seed_stems):
                cand_prod_files.append(rf)
            if len(cand_prod_files) >= max_scan_files:
                break

    callers_of_leaf: dict[str, list[dict[str, Any]]] = defaultdict(list)
    subclasses_of_base: dict[str, set[str]] = defaultdict(set)
    methods_of_class: dict[str, set[str]] = defaultdict(set)

    for rf in cand_prod_files[:max_scan_files]:
        dp = _parse_prod_file_deep_contracts(index, rf)
        if not dp:
            continue
        for callee_lf, c_list in (dp.get("callers_of_leaf") or {}).items():
            callers_of_leaf[callee_lf].extend(c_list)
        for cls_nm, b_list in (dp.get("class_bases_by_name") or {}).items():
            for b_nm in b_list:
                subclasses_of_base[b_nm].add(cls_nm)
        for qn, frec in (dp.get("funcs_by_qual") or {}).items():
            if frec.get("class_name"):
                methods_of_class[str(frec["class_name"])].add(str(frec["leaf"]).lower())

    # BFS upward from `seed_target_leaves`
    entrypoints: dict[str, dict[str, Any]] = {}
    queue: deque[tuple[str, int, str, list[str]]] = deque()
    visited_min_hop: dict[str, int] = {}

    for s_lf in sorted(seed_target_leaves):
        if len(s_lf) < 3 or s_lf in _UBIQUITOUS_METHOD_LEAVES:
            continue
        visited_min_hop[s_lf] = 0
        queue.append((s_lf, 0, s_lf, [s_lf]))

    while queue:
        cur_lf, hop, root_seed, chain = queue.popleft()
        if hop >= max_hops:
            continue
        next_hop = hop + 1
        for caller in callers_of_leaf.get(cur_lf) or []:
            c_leaf = str(caller["caller_leaf"])
            c_low = c_leaf.lower()
            if len(c_low) < 3 or c_low in _UBIQUITOUS_METHOD_LEAVES:
                continue
            direct_t_cnt = len(index.tests_by_called_leaf_lower.get(c_low) or [])
            # Prevent fan-out explosion through overly broad utility helpers (> 160 test callers)
            if direct_t_cnt > 160:
                continue
            new_chain = [c_leaf, *chain]
            prev_best = visited_min_hop.get(c_low, 99)
            if next_hop < prev_best:
                visited_min_hop[c_low] = next_hop
                entrypoints[c_low] = {
                    "entrypoint_leaf": c_leaf,
                    "entrypoint_qual": str(caller["caller_qual"]),
                    "rel_path": str(caller["rel_path"]),
                    "seed_target": root_seed,
                    "prod_hops": next_hop,
                    "chain": " -> ".join(new_chain),
                    "direct_test_caller_count": direct_t_cnt,
                }
                if next_hop < max_hops and direct_t_cnt <= 90:
                    queue.append((c_low, next_hop, root_seed, new_chain))

    return entrypoints


def discover_indirect_call_candidates(
    index: RepoSourceIndex,
    task_markdown: str,
    *,
    clues: TaskClues | None = None,
    spec: BaseProdImplicitSpec | None = None,
    max_hops: int = 4,
    max_candidates: int = 45,
) -> tuple[dict[str, IndirectCallHit], dict[str, Any]]:
    """Discover indirect test callers via 1-4 hop prod chains, 1-2 hop test helpers/fixtures, and CLI subcommands."""
    if clues is None:
        clues = extract_task_clues(task_markdown)
    if spec is None:
        spec = extract_base_prod_implicit_spec(task_markdown, index, clues=clues)

    seed_files = list(spec.grounded_prod_files[:6])
    for p_item in clues.explicit_paths:
        rp = str(p_item.get("path") or "").strip("/")
        if rp in index.file_hashes and not PORTABLE_TEST_RE.search(rp) and rp not in seed_files:
            seed_files.append(rp)

    explicit_sym_low = {
        str(s).rsplit(".", 1)[-1].lower() for s in spec.sanitized_symbols if s
    } | {
        str(it.get("symbol") or "").rsplit(".", 1)[-1].lower()
        for it in clues.explicit_symbols
        if it.get("symbol")
    }

    def _is_specific_seed_leaf(lf_low: str) -> bool:
        if len(lf_low) < 3 or lf_low in _UBIQUITOUS_METHOD_LEAVES:
            return False
        # Exclude repository-wide mega-hub classes/helpers (> 120 direct test callers) from upward expansion
        if len(index.tests_by_called_leaf_lower.get(lf_low) or []) > 120:
            return False
        return True

    seed_leaves: set[str] = set()
    for d in spec.grounded_prod_defs[:8]:
        lf = str(d.get("leaf") or "").lower()
        if _is_specific_seed_leaf(lf):
            seed_leaves.add(lf)
            if d.get("kind") == "method" and "." in str(d.get("qual_name") or ""):
                cls_low = str(d["qual_name"]).split(".", 1)[0].lower()
                if len(cls_low) >= 4 and _is_specific_seed_leaf(cls_low):
                    seed_leaves.add(cls_low)
    for raw_s in spec.sanitized_symbols[:12]:
        lf = raw_s.rsplit(".", 1)[-1].lower()
        if not lf.startswith("test") and not is_noise_symbol_token(lf) and lf in index.prod_by_leaf_lower:
            if len(index.prod_by_leaf_lower.get(lf) or []) <= 15 and _is_specific_seed_leaf(lf):
                seed_leaves.add(lf)

    explicit_seed_leaves = seed_leaves & explicit_sym_low
    upward_eps: dict[str, dict[str, Any]] = {}
    if explicit_seed_leaves:
        upward_eps.update(
            trace_upward_prod_entrypoints(
                index,
                seed_prod_files=seed_files[:6],
                seed_target_leaves=explicit_seed_leaves,
                max_hops=max_hops,
            )
        )
    unreached_implicit_seeds = (seed_leaves - explicit_seed_leaves) - set(upward_eps.keys())
    if unreached_implicit_seeds:
        imp_eps = trace_upward_prod_entrypoints(
            index,
            seed_prod_files=seed_files[:6],
            seed_target_leaves=unreached_implicit_seeds,
            max_hops=max_hops,
        )
        for ep_k, ep_v in imp_eps.items():
            if ep_k not in upward_eps and ep_k not in explicit_seed_leaves:
                upward_eps[ep_k] = ep_v
    t_indirect = build_or_get_tree_test_indirect_index(index)

    best_hits: dict[str, IndirectCallHit] = {}

    def _record_hit(
        tid: str,
        target_sym: str,
        entry_sym: str,
        p_hops: int,
        t_hops: int,
        b_kind: str,
        chain_s: str,
        fanout: int,
    ) -> None:
        if p_hops == 0 and t_hops == 0 and b_kind == "direct":
            return  # Already handled by 0-hop direct call channel
        tot_hops = max(1, p_hops + t_hops)
        # Higher specificity (smaller fanout) and fewer hops score higher
        fanout_discount = 1.0 / (1.0 + 0.035 * max(0, fanout - 3))
        hop_discount = 1.0 / (0.75 + 0.25 * tot_hops)
        sc = round(10.0 * fanout_discount * hop_discount, 5)
        cur = best_hits.get(tid)
        if cur is None or sc > cur.indirect_score:
            best_hits[tid] = IndirectCallHit(
                test_id=tid,
                target_symbol=target_sym,
                entrypoint_symbol=entry_sym,
                prod_hops=p_hops,
                test_hops=t_hops,
                bridge_kind=b_kind,
                chain_summary=chain_s,
                indirect_score=sc,
            )

    # A) Seed target (`prod_hops = 0` for explicit symbols; `prod_hops = 1` direct callers for implicit-only defs)
    for imp_lf in sorted(unreached_implicit_seeds):
        imp_direct_tids = index.tests_by_called_leaf_lower.get(imp_lf) or []
        if 1 <= len(imp_direct_tids) <= 90:
            for tid in imp_direct_tids:
                _record_hit(
                    tid,
                    imp_lf,
                    imp_lf,
                    1,
                    0,
                    "implicit_grounded_def_caller",
                    f"implicit_spec -> {imp_lf}",
                    len(imp_direct_tids),
                )

    for s_lf in sorted(seed_leaves):
        h1_list = t_indirect["helper_1hop"].get(s_lf) or []
        if 1 <= len(h1_list) <= 80:
            for tid in h1_list:
                _record_hit(tid, s_lf, s_lf, 0, 1, "test_helper_or_setup_1hop", f"test -> helper/setUp -> {s_lf}", len(h1_list))
        h2_list = t_indirect["helper_2hop"].get(s_lf) or []
        if 1 <= len(h2_list) <= 60:
            for tid in h2_list:
                _record_hit(tid, s_lf, s_lf, 0, 2, "test_helper_2hop", f"test -> h1 -> h2 -> {s_lf}", len(h2_list))
        fx_list = t_indirect["fixture_1hop"].get(s_lf) or []
        if 1 <= len(fx_list) <= 70:
            for tid in fx_list:
                _record_hit(tid, s_lf, s_lf, 0, 1, "fixture_factory_1hop", f"test(fixture) -> {s_lf}", len(fx_list))

    # B) 1..4 hop upward production entrypoints (`prod_hops = 1..4`) reached directly or via 1-hop test helper/fixture
    for ep_low, ep_info in upward_eps.items():
        p_hops = int(ep_info["prod_hops"])
        s_tgt = str(ep_info["seed_target"])
        ep_sym = str(ep_info["entrypoint_leaf"])
        chain_s = str(ep_info["chain"])

        direct_tids = index.tests_by_called_leaf_lower.get(ep_low) or []
        if 1 <= len(direct_tids) <= 110:
            for tid in direct_tids:
                _record_hit(tid, s_tgt, ep_sym, p_hops, 0, f"prod_chain_{p_hops}hop", chain_s, len(direct_tids))

        if p_hops <= 3:
            h1_tids = t_indirect["helper_1hop"].get(ep_low) or []
            if 1 <= len(h1_tids) <= 60:
                for tid in h1_tids:
                    _record_hit(tid, s_tgt, ep_sym, p_hops, 1, f"prod_{p_hops}hop_plus_helper", f"helper -> {chain_s}", len(h1_tids))
            fx_tids = t_indirect["fixture_1hop"].get(ep_low) or []
            if 1 <= len(fx_tids) <= 60:
                for tid in fx_tids:
                    _record_hit(tid, s_tgt, ep_sym, p_hops, 1, f"prod_{p_hops}hop_plus_fixture", f"fixture -> {chain_s}", len(fx_tids))

    # C) CLI subcommand string dispatch (`call_command('subcmd')` matching grounded module stems / target leaves)
    subcmd_candidates: set[str] = set()
    for rf in seed_files:
        st = Path(rf).stem.lower().lstrip("_")
        if len(st) >= 4 and st not in _GENERIC_PATH_PARTS:
            subcmd_candidates.add(st)
            if st.endswith("s") and len(st) >= 6:
                subcmd_candidates.add(st[:-1])
    for s_lf in seed_leaves:
        for tok in s_lf.split("_"):
            if len(tok) >= 5 and tok not in _GENERIC_PATH_PARTS:
                subcmd_candidates.add(tok)

    for cmd_tok in sorted(subcmd_candidates):
        cli_tids = t_indirect["cli_subcmd"].get(cmd_tok) or []
        if 1 <= len(cli_tids) <= 50:
            for tid in cli_tids:
                _record_hit(
                    tid,
                    cmd_tok,
                    f"cli:{cmd_tok}",
                    1,
                    0,
                    "cli_subcommand_string_dispatch",
                    f"call_command('{cmd_tok}') -> {cmd_tok}",
                    len(cli_tids),
                )

    ordered = sorted(best_hits.values(), key=lambda h: (-h.indirect_score, h.prod_hops + h.test_hops, h.test_id))[:max_candidates]
    out_map = {h.test_id: h for h in ordered}
    diag = {
        "version": INDIRECT_BRIDGE_VERSION,
        "seed_prod_files": seed_files[:6],
        "seed_target_leaves": sorted(seed_leaves),
        "upward_prod_entrypoints_found": len(upward_eps),
        "total_indirect_test_hits": len(best_hits),
        "retained_indirect_candidates": len(out_map),
    }
    return out_map, diag
