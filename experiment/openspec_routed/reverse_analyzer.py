"""Host-only M3/M4 4-stage forward trace aggregator & 3-level Gold backward fault analyzer.

Strictly operates on `Train` split ONLY (`HOST-ten-repo-labels.json` restricted to `split == 'train'`).
Never modifies any experiment execution directory or mounts host data into containers.

Implements the approved two-phase white-box protocol:
1. Extract 4-stage forward trace from OpenSpec-Routed v2.4 runs (`① Spec -> ② Retrieval/Read -> ③ Judgment/FV -> ④ Published P`).
2. Trace backward from Gold updated test cases `G` + Gold test patches + Base repository AST/configs
   (`④->③` judgment fault, `③->②` retrieval/scope fault, `②->①` missing Spec clauses `ΔS`),
   explicitly mapping PR-absent localization requirements to:
   - `Q2a..Q2d`: Base Repository Implicit Constraints (granularity/parametrize idioms, config/warning/mypy/fixture gates,
     base-class/mixin/checker/mock coupling, registry & sibling symmetry)
   - `Q3a..Q3d`: SE & Testing Common Sense (backward-compatible aggregate/parametrize expansion, deprecation/default dual impact,
     helper-vs-inline edit boundary, positive/negative exception symmetry)
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import configparser
from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import tokenize
import tomllib
from typing import Any

PROJECT = Path("/data2/wangzuohit/NLPU-worktrees/openspec-routed-v3-multirepo")
DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1")
V24_SCRAPY30_ROOT = Path("/data2/wangzuohit/NLPU-experiments/test-intention/openspec-routed-v2.4-slim-full30-r2-20261201")
SCRAPY_ROUND_TASKS = V24_SCRAPY30_ROOT / "execution-root/sdd-bench/scrapy-sdd/batch/runs/round-9e66c2541a847b8b3e5b4228/tasks"

RAW_PR_SOURCES: dict[str, Path] = {
    "scrapy/scrapy": Path("/data2/wangzuohit/NLPU-experiments/test-intention/b2-experiment-20261120-v1/execution-root/output/raw_prs/scrapy__scrapy.jsonl"),
    "pandas-dev/pandas": Path("/data2/wangzuohit/NLPU-experiments/multi-repo-collection-20261119-v1/pandas-dev__pandas/raw_prs/pandas-dev__pandas.jsonl"),
    "matplotlib/matplotlib": Path("/data2/wangzuohit/NLPU-experiments/multi-repo-collection-20261119-v1/matplotlib__matplotlib/raw_prs/matplotlib__matplotlib.jsonl"),
    "ansible/ansible": Path("/data2/wangzuohit/NLPU-experiments/multi-repo-collection-20261119-v1/ansible__ansible/raw_prs/ansible__ansible.jsonl"),
    "django/django": Path("/data2/wangzuohit/NLPU-experiments/new-repos-closed-pr-20261127-v1/django__django/raw_prs/django__django.jsonl"),
    "scikit-learn/scikit-learn": Path("/data2/wangzuohit/NLPU-experiments/new-repos-closed-pr-20261127-v1/scikit-learn__scikit-learn/raw_prs/scikit-learn__scikit-learn.jsonl"),
    "psf/requests": Path("/data2/wangzuohit/NLPU-experiments/new-repos-closed-pr-20261127-v1/psf__requests/raw_prs/psf__requests.jsonl"),
}

PORTABLE_TEST_RE = re.compile(r"(^|/)tests?/|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$", re.I)
TEST_ID_RE = re.compile(r"([A-Za-z0-9_./-]+\.py)::([A-Za-z_][A-Za-z0-9_.]*)")
PY_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.py)(?![A-Za-z0-9_./-])")


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_raw_pr_patches(needed_by_repo: dict[str, set[int]]) -> dict[tuple[str, int], dict[str, Any]]:
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for repo, pr_ids in needed_by_repo.items():
        src = RAW_PR_SOURCES.get(repo)
        if not src or not src.is_file():
            continue
        with src.open(encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                pid = int(rec["pr_id"])
                if pid in pr_ids:
                    test_patches = {}
                    prod_patches = {}
                    for cf in rec.get("changed_files") or []:
                        fn = cf.get("filename", "")
                        patch = cf.get("patch") or ""
                        if PORTABLE_TEST_RE.search(fn):
                            test_patches[fn] = {"status": cf.get("status"), "patch": patch, "additions": cf.get("additions", 0), "deletions": cf.get("deletions", 0)}
                        else:
                            prod_patches[fn] = {"status": cf.get("status"), "patch": patch, "additions": cf.get("additions", 0), "deletions": cf.get("deletions", 0)}
                    out[(repo, pid)] = {
                        "test_patches": test_patches,
                        "prod_files": sorted(prod_patches.keys()),
                        "prod_patches": prod_patches,
                    }
    return out


def draft_to_set(draft_doc: dict[str, Any] | None) -> set[str]:
    if not draft_doc or not isinstance(draft_doc.get("candidates"), list):
        return set()
    res: set[str] = set()
    for c in draft_doc["candidates"]:
        p = c.get("path", "")
        for s in c.get("symbols") or []:
            if p and s:
                res.add(f"{p}::{s}")
    return res


def compute_prf(pred: set[str], gold: set[str]) -> dict[str, Any]:
    tp = len(pred & gold)
    fp = len(pred - gold)
    fn = len(gold - pred)
    if not gold:
        p = 1.0 if not pred else 0.0
        r = 1.0
        f1 = 1.0 if not pred else 0.0
    else:
        p = tp / len(pred) if pred else 0.0
        r = tp / len(gold)
        f1 = (2 * p * r / (p + r)) if (p + r) > 0 else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "pred_count": len(pred),
        "gold_count": len(gold),
        "empty_prediction": len(pred) == 0,
        "precision": round(p, 6),
        "recall": round(r, 6),
        "f1": round(f1, 6),
    }


def extract_spec_stage(planning_dir: Path) -> dict[str, Any]:
    change_dirs = [
        d for d in sorted(planning_dir.iterdir())
        if d.is_dir() and d.name not in {"archive", ".detect-progress"} and not d.name.startswith(".")
    ] if planning_dir.is_dir() else []

    if not change_dirs:
        return {
            "has_change_dir": False,
            "change_name": None,
            "declared_stage1_route": None,
            "declared_stage2_route": None,
            "skip_specs": None,
            "artifacts_present": [],
            "proposal_chars": 0,
            "specs_chars": 0,
            "design_chars": 0,
            "tasks_chars": 0,
            "proposal_excerpt": "",
            "tasks_excerpt": "",
            "spec_mentioned_paths": [],
        }

    cdir = change_dirs[0]
    proposal_text = (cdir / "proposal.md").read_text(encoding="utf-8", errors="replace") if (cdir / "proposal.md").is_file() else ""
    design_text = (cdir / "design.md").read_text(encoding="utf-8", errors="replace") if (cdir / "design.md").is_file() else ""
    tasks_text = (cdir / "tasks.md").read_text(encoding="utf-8", errors="replace") if (cdir / "tasks.md").is_file() else ""
    specs_texts = []
    if (cdir / "specs").is_dir():
        for sp in sorted((cdir / "specs").rglob("*.md")):
            specs_texts.append(sp.read_text(encoding="utf-8", errors="replace"))
    specs_joined = "\n".join(specs_texts)

    openspec_meta = (cdir / ".openspec.yaml").read_text(encoding="utf-8", errors="replace") if (cdir / ".openspec.yaml").is_file() else ""
    skip_specs = "skip_specs: true" in openspec_meta.lower()

    m1 = re.search(r"\b(1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING)\b", proposal_text)
    m2 = re.findall(r"\b(2-P1|2-P2|2-T1|2-T2)\b", proposal_text)

    combined_spec = f"{proposal_text}\n{specs_joined}\n{design_text}\n{tasks_text}"
    spec_paths = sorted(set(PY_PATH_RE.findall(combined_spec)))
    artifacts = [name for name, txt in [("proposal", proposal_text), ("specs", specs_joined), ("design", design_text), ("tasks", tasks_text)] if txt.strip()]

    return {
        "has_change_dir": True,
        "change_name": cdir.name,
        "declared_stage1_route": m1.group(1) if m1 else None,
        "declared_stage2_route": m2[0] if m2 else None,
        "declared_stage2_all": sorted(set(m2)),
        "skip_specs": skip_specs,
        "artifacts_present": artifacts,
        "proposal_chars": len(proposal_text),
        "specs_chars": len(specs_joined),
        "design_chars": len(design_text),
        "tasks_chars": len(tasks_text),
        "proposal_excerpt": proposal_text[:1500],
        "tasks_excerpt": tasks_text[:1500],
        "spec_mentioned_paths": spec_paths,
        "full_spec_text": combined_spec,
    }


def parse_agent_jsonl_trace(jsonl_path: Path) -> dict[str, Any]:
    if not jsonl_path.is_file():
        return {
            "command_count": 0,
            "ti_search_queries": [],
            "fv_commands": [],
            "z3_verdicts": [],
            "intermediate_saves": 0,
            "retrieved_test_files": set(),
            "inspected_test_files": set(),
            "retrieved_test_ids": set(),
        }

    cmd_count = 0
    ti_queries: list[str] = []
    fv_cmds: list[str] = []
    z3_verdicts: list[dict[str, str]] = []
    intermediate_saves = 0
    retrieved_files: set[str] = set()
    inspected_files: set[str] = set()
    retrieved_ids: set[str] = set()

    inspect_File_verbs = ("read.py source", "read.py show", "fv.py ast-scope", "sed -n", "head ", "tail ", "cat ", "nl -ba")

    with jsonl_path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") != "item.completed":
                continue
            item = ev.get("item") or {}
            if item.get("type") != "command_execution":
                continue
            cmd = item.get("command") or ""
            out = item.get("aggregated_output") or ""
            cmd_count += 1

            if "read.py" in cmd and "search" in cmd:
                qs = re.findall(r"--query\s+(['\"]?[^'\"\s]+['\"]?)", cmd)
                ti_queries.extend(q.strip("'\"") for q in qs)
            if "/run/fv-tools/fv.py" in cmd or "fv.py" in cmd:
                fv_sub = re.findall(r"fv\.py\s+([a-z0-9_-]+)", cmd)
                fv_cmds.extend(fv_sub or ["fv.py"])
                if "z3-verify" in cmd and out.strip().startswith("{"):
                    try:
                        zdoc = json.loads(out)
                        for v in zdoc.get("verdicts") or []:
                            z3_verdicts.append({"id": v.get("id", ""), "verdict": v.get("verdict", ""), "reason": v.get("reason", "")})
                    except ValueError:
                        pass
            if "contract.py" in cmd and " save" in cmd:
                intermediate_saves += 1

            for p_match, sym_match in TEST_ID_RE.findall(cmd + "\n" + out):
                norm_p = p_match.lstrip("./")
                if PORTABLE_TEST_RE.search(norm_p):
                    retrieved_files.add(norm_p)
                    retrieved_ids.add(f"{norm_p}::{sym_match}")

            for p_only in PY_PATH_RE.findall(cmd + "\n" + out):
                norm_p = p_only.lstrip("./")
                if PORTABLE_TEST_RE.search(norm_p):
                    retrieved_files.add(norm_p)

            if any(v in cmd for v in inspect_File_verbs) or ("python3" in cmd and ("open(" in cmd or "read_text" in cmd)):
                for p_only in PY_PATH_RE.findall(cmd + "\n" + out[:4000]):
                    norm_p = p_only.lstrip("./")
                    if PORTABLE_TEST_RE.search(norm_p):
                        inspected_files.add(norm_p)

    return {
        "command_count": cmd_count,
        "ti_search_queries": ti_queries,
        "fv_commands": fv_cmds,
        "z3_verdicts": z3_verdicts,
        "intermediate_saves": intermediate_saves,
        "retrieved_test_files": retrieved_files,
        "inspected_test_files": inspected_files,
        "retrieved_test_ids": retrieved_ids,
    }


def scan_repo_config_gates(base_repo: Path) -> dict[str, Any]:
    filterwarnings_error = False
    mypy_configured = False
    mypy_untyped_overrides: list[str] = []
    conftest_fixtures: set[str] = set()
    autouse_fixtures: set[str] = set()

    pyproj = base_repo / "pyproject.toml"
    if pyproj.is_file():
        try:
            data = tomllib.loads(pyproj.read_text(encoding="utf-8", errors="replace"))
            pytest_ini = data.get("tool", {}).get("pytest", {}).get("ini_options", {})
            fw = pytest_ini.get("filterwarnings") or []
            if any(str(x).strip().startswith("error") for x in fw):
                filterwarnings_error = True
            mypy_sec = data.get("tool", {}).get("mypy")
            if mypy_sec:
                mypy_configured = True
                for ov in mypy_sec.get("overrides") or []:
                    if ov.get("check_untyped_defs") is False:
                        mods = ov.get("module") or []
                        mypy_untyped_overrides.extend([mods] if isinstance(mods, str) else mods)
        except Exception:
            pass

    for cfg_name in ("pytest.ini", "setup.cfg", "tox.ini", "mypy.ini"):
        cp_path = base_repo / cfg_name
        if cp_path.is_file():
            txt = cp_path.read_text(encoding="utf-8", errors="replace")
            if "filterwarnings" in txt and re.search(r"^\s*error\b", txt, re.M):
                filterwarnings_error = True
            if "[mypy" in txt:
                mypy_configured = True

    for cf in base_repo.rglob("conftest.py"):
        if ".git" in cf.parts:
            continue
        try:
            with tokenize.open(cf) as s:
                tree = ast.parse(s.read())
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for dec in node.decorator_list:
                        dec_txt = ast.unparse(dec)
                        if "fixture" in dec_txt:
                            conftest_fixtures.add(node.name)
                            if "autouse=True" in dec_txt.replace(" ", ""):
                                autouse_fixtures.add(node.name)
        except Exception:
            continue

    return {
        "filterwarnings_error": filterwarnings_error,
        "mypy_configured": mypy_configured,
        "mypy_untyped_override_count": len(mypy_untyped_overrides),
        "conftest_fixtures": conftest_fixtures,
        "autouse_fixtures": sorted(autouse_fixtures),
    }


def analyze_base_test_file(base_repo: Path, rel_path: str, conftest_fixtures: set[str]) -> dict[str, Any]:
    fpath = base_repo / rel_path
    if not fpath.is_file():
        return {"exists": False, "tests": {}, "file_profile": {}}
    try:
        with tokenize.open(fpath) as s:
            src = s.read()
        tree = ast.parse(src)
    except Exception:
        return {"exists": False, "tests": {}, "file_profile": {}}

    local_fixtures: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any("fixture" in ast.unparse(d) for d in n.decorator_list):
                local_fixtures.add(n.name)
    all_known_fixtures = conftest_fixtures | local_fixtures

    tests_info: dict[str, dict[str, Any]] = {}

    def visit(body: list[ast.stmt], scope: tuple[str, ...] = (), bases: list[str] = []) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                cls_bases = [ast.unparse(b) for b in node.bases]
                visit(node.body, (*scope, node.name), cls_bases)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decs = [ast.unparse(d) for d in node.decorator_list]
                if not node.name.startswith("test") or any("fixture" in d for d in decs):
                    continue
                sym = ".".join((*scope, node.name))
                assert_cnt = 0
                raises_cnt = 0
                warns_cnt = 0
                unconstrained_mock = False
                calls: list[str] = []
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assert):
                        assert_cnt += 1
                    elif isinstance(sub, ast.Call):
                        fn_s = ast.unparse(sub.func)
                        short_fn = fn_s.split(".")[-1]
                        calls.append(short_fn)
                        if short_fn.startswith("assert") or short_fn in {"check_estimator"}:
                            assert_cnt += 1
                        if short_fn in {"raises", "assertRaises", "assertRaisesRegex", "raises_regex"}:
                            raises_cnt += 1
                        if short_fn in {"warns", "assertWarns", "assertWarnsRegex", "deprecated_call"}:
                            warns_cnt += 1
                        if short_fn in {"Mock", "MagicMock", "patch"}:
                            kw_names = {kw.arg for kw in sub.keywords if kw.arg}
                            if not (kw_names & {"spec", "spec_set", "autospec"}):
                                unconstrained_mock = True
                params = [a.arg for a in node.args.args if a.arg not in {"self", "cls"}]
                used_fixtures = sorted(set(params) & all_known_fixtures)
                is_parametrized = any("parametrize" in d for d in decs)
                line_span = (getattr(node, "end_lineno", node.lineno) or node.lineno) - node.lineno + 1
                non_std_bases = [b for b in bases if b not in {"unittest.TestCase", "TestCase", "object"}]
                tests_info[sym] = {
                    "symbol": sym,
                    "lineno": node.lineno,
                    "line_span": line_span,
                    "assertion_count": assert_cnt,
                    "raises_count": raises_cnt,
                    "warns_count": warns_cnt,
                    "is_parametrized": is_parametrized,
                    "decorators": decs[:5],
                    "owner_bases": non_std_bases,
                    "used_fixtures": used_fixtures,
                    "unconstrained_mock": unconstrained_mock,
                    "called_symbols": sorted(set(calls))[:40],
                }

    visit(tree.body)
    total_t = len(tests_info)
    param_ratio = round(sum(1 for v in tests_info.values() if v["is_parametrized"]) / total_t, 3) if total_t else 0.0
    avg_asserts = round(sum(v["assertion_count"] for v in tests_info.values()) / total_t, 2) if total_t else 0.0
    return {
        "exists": True,
        "tests": tests_info,
        "file_profile": {
            "total_tests_in_file": total_t,
            "parametrized_ratio": param_ratio,
            "avg_assertions_per_test": avg_asserts,
            "granularity_style": (
                "PARAMETRIZED_TABLE_DRIVEN" if param_ratio >= 0.35
                else ("AGGREGATE_MULTI_ASSERT" if avg_asserts >= 3.5 else "ATOMIC_SINGLE_SCENARIO")
            ),
        },
    }


def classify_gold_test_patch(patch_text: str) -> list[str]:
    if not patch_text:
        return ["NO_PATCH_CACHED"]
    added = [ln[1:] for ln in patch_text.split("\n") if ln.startswith("+") and not ln.startswith("+++")]
    removed = [ln[1:] for ln in patch_text.split("\n") if ln.startswith("-") and not ln.startswith("---")]
    tags: list[str] = []
    add_join = "\n".join(added)
    rem_join = "\n".join(removed)

    if "parametrize" in patch_text or (added and not removed and any(re.match(r"^\s*[\(\[\{]", ln) for ln in added)):
        tags.append("EXPAND_PARAMETRIZE_OR_CASE_TABLE")
    if added and not removed and any("assert" in ln for ln in added):
        tags.append("IN_PLACE_APPEND_ASSERTION")
    if removed and any("assert" in ln or "raises" in ln for ln in removed + added):
        tags.append("MODIFY_EXISTING_ASSERTION_OR_EXCEPTION")
    if any(w in add_join + rem_join for w in ("DeprecationWarning", "FutureWarning", "UserWarning", "warns(", "deprecated_call")):
        tags.append("DEPRECATION_OR_WARNING_ASSERTION_UPDATE")
    if re.search(r":\s*[A-Za-z_\[\]| ]+\s*(?:=|\)|->)", add_join) or "type: ignore" in add_join + rem_join:
        tags.append("TYPE_ANNOTATION_OR_MYPY_UPDATE")
    if not tags:
        tags.append("CALL_SIGNATURE_FIXTURE_OR_SETUP_UPDATE")
    return tags


def classify_fn_extractability(
    *,
    g_path: str,
    g_sym: str,
    t_info: dict[str, Any],
    f_prof: dict[str, Any],
    repo_gates: dict[str, Any],
    patch_tags: list[str],
    pr_public_text: str,
    empty_pred: bool,
    fault_layer: str,
) -> dict[str, Any]:
    pub_low = pr_public_text.lower()
    stem = PurePosixPath(g_path).stem.lower()
    leaf_sym = g_sym.split(".")[-1].lower()
    target_core = re.sub(r"^test_?", "", leaf_sym)

    # Check explicit mention in PR/Issue
    explicit_test_mentioned = (g_path.lower() in pub_low) or (leaf_sym in pub_low)
    called_mentioned = [c for c in t_info.get("called_symbols", []) if len(c) >= 4 and not c.startswith("assert") and c.lower() in pub_low]

    q2_codes: list[str] = []
    q3_codes: list[str] = []

    # Q2a: Test file granularity & in-place expansion idiom
    if (
        t_info.get("is_parametrized")
        or t_info.get("assertion_count", 0) >= 4
        or t_info.get("line_span", 0) >= 22
        or f_prof.get("granularity_style") in {"PARAMETRIZED_TABLE_DRIVEN", "AGGREGATE_MULTI_ASSERT"}
        or "IN_PLACE_APPEND_ASSERTION" in patch_tags
        or "EXPAND_PARAMETRIZE_OR_CASE_TABLE" in patch_tags
    ):
        q2_codes.append("Q2a_TEST_GRANULARITY_IN_PLACE_EXPANSION")

    # Q2b: Repo config / warning / typing / fixture gate
    if (
        (repo_gates.get("filterwarnings_error") and "DEPRECATION_OR_WARNING_ASSERTION_UPDATE" in patch_tags)
        or (repo_gates.get("mypy_configured") and "TYPE_ANNOTATION_OR_MYPY_UPDATE" in patch_tags)
        or bool(t_info.get("used_fixtures"))
        or bool(repo_gates.get("autouse_fixtures"))
    ):
        q2_codes.append("Q2b_REPO_CONFIG_WARNING_TYPING_FIXTURE_GATE")

    # Q2c: Inheritance / shared checker / unconstrained mock
    if t_info.get("owner_bases") or t_info.get("unconstrained_mock"):
        q2_codes.append("Q2c_BASECLASS_INHERITANCE_OR_MOCK_COUPLING")

    # Q2d: Sibling / module naming symmetry
    if stem.replace("test_", "") in pub_low or (target_core and len(target_core) >= 4 and target_core in pub_low):
        q2_codes.append("Q2d_MODULE_TEST_NAMING_OR_SIBLING_SYMMETRY")

    # Q3 Common Sense rules
    if empty_pred or "IN_PLACE_APPEND_ASSERTION" in patch_tags or "EXPAND_PARAMETRIZE_OR_CASE_TABLE" in patch_tags:
        q3_codes.append("Q3a_BACKWARD_COMPAT_AGGREGATE_REGRESSION_EXPANSION")
    if "DEPRECATION_OR_WARNING_ASSERTION_UPDATE" in patch_tags or any(w in pub_low for w in ("deprecat", "default", "warning", "rename", "drop ", "remove ")):
        q3_codes.append("Q3b_DEPRECATION_OR_DEFAULT_DUAL_IMPACT")
    if fault_layer in {"L1_EXACT_ID_REJECTED_IN_JUDGMENT", "L1_FILE_INSPECTED_METHOD_MISSED"}:
        q3_codes.append("Q3c_INLINE_VS_HELPER_EDIT_BOUNDARY")
    if t_info.get("raises_count", 0) > 0:
        q3_codes.append("Q3d_POSITIVE_NEGATIVE_EXCEPTION_SYMMETRY")

    if explicit_test_mentioned:
        primary = "Q1_EXPLICIT_IN_PR_OR_ISSUE"
    elif q2_codes and q3_codes:
        primary = "Q2_PLUS_Q3_IMPLICIT_AND_COMMON_SENSE"
    elif q2_codes:
        primary = "Q2_REPO_IMPLICIT_CONSTRAINT"
    elif q3_codes or called_mentioned:
        primary = "Q3_SE_TESTING_COMMON_SENSE"
    else:
        primary = "Q4_WEAKLY_ANCHORED_OR_DESIGN_DEPENDENT"

    return {
        "primary_extractability": primary,
        "explicit_test_mentioned_in_pr": explicit_test_mentioned,
        "called_symbols_in_pr": called_mentioned[:10],
        "q2_implicit_constraints": q2_codes,
        "q3_common_sense_rules": q3_codes,
    }


def run_analysis(train_run_dir: Path, out_dir: Path) -> dict[str, Any]:
    manifest = read_json(DATA_ROOT / "split-manifest.json")
    host_labels = read_json(DATA_ROOT / "host-only/HOST-ten-repo-labels.json")
    enriched_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for line in (DATA_ROOT / "ten-repo-enriched-prs.jsonl").read_text(encoding="utf-8").split("\n"):
        if line.strip():
            obj = json.loads(line)
            enriched_by_key[(obj["repo"], int(obj["pr_id"]))] = obj

    train_rows = [r for r in manifest["records"] if r["split"] == "train" and r["active"] is True]
    needed_by_repo: dict[str, set[int]] = defaultdict(set)
    for r in train_rows:
        needed_by_repo[r["repo"]].add(int(r["pr_id"]))
    raw_patches = load_raw_pr_patches(needed_by_repo)

    repo_gates_cache: dict[str, dict[str, Any]] = {}
    file_ast_cache: dict[tuple[str, str], dict[str, Any]] = {}

    cards_dir = out_dir / "reverse_cards"
    cards_dir.mkdir(parents=True, exist_ok=True)

    task_summaries = []
    fn_fault_counter: Counter[str] = Counter()
    fn_primary_counter: Counter[str] = Counter()
    q2_counter: Counter[str] = Counter()
    q3_counter: Counter[str] = Counter()
    patch_tag_counter: Counter[str] = Counter()

    completed_count = 0
    for r in train_rows:
        tid = r["task_id"]
        repo = r["repo"]
        pr_id = int(r["pr_id"])
        is_reused = r.get("v24_status") == "REUSE_SEALED_V24"

        if is_reused:
            st_root = SCRAPY_ROUND_TASKS / tid / "runs/openspec/detect"
            exec_dirs = sorted((st_root / "executions").glob("*/attempt-1"))
            att_dir = exec_dirs[-1]
            planning_dir = att_dir / "sdd-artifacts"
            draft_path = att_dir / "detection-draft.json"
            jsonl_path = att_dir / "agent.jsonl"
            usage_path = att_dir / "token-usage.json"
            state = "DETECT_SEALED"
        else:
            t_dir = train_run_dir / "tasks" / tid
            seal_path = t_dir / "seal.json"
            if not seal_path.is_file():
                continue
            seal_doc = read_json(seal_path)
            state = seal_doc["state"]
            planning_dir = t_dir / "planning-artifacts"
            draft_path = planning_dir / "detection-draft.json"
            jsonl_path = t_dir / "output/agent.jsonl"
            usage_path = t_dir / "output/token-usage.json"

        completed_count += 1
        draft_doc = read_json(draft_path) if (state == "DETECT_SEALED" and draft_path.is_file()) else None
        pred_set = draft_to_set(draft_doc)
        gold_set = set(host_labels[tid]["gold_testcases"])
        prf = compute_prf(pred_set, gold_set)
        usage_doc = read_json(usage_path) if usage_path.is_file() else {}

        spec_st = extract_spec_stage(planning_dir)
        trace_st = parse_agent_jsonl_trace(jsonl_path)

        base_snap = Path(r["base_snapshot_path"])
        snap_key = str(base_snap)
        if snap_key not in repo_gates_cache:
            repo_gates_cache[snap_key] = scan_repo_config_gates(base_snap)
        rgates = repo_gates_cache[snap_key]

        enr = enriched_by_key[(repo, pr_id)]
        iss_txt = "\n".join(f"{x.get('title', '')}\n{x.get('body', '')}" for x in (enr.get("inlined_issues") or []))
        pr_public_text = f"{enr.get('title', '')}\n{enr.get('body', '')}\n{iss_txt}"
        patch_bundle = raw_patches.get((repo, pr_id), {"test_patches": {}, "prod_files": [], "prod_patches": {}})

        fn_analyses = []
        for g in sorted(gold_set - pred_set):
            g_path, g_sym = g.split("::", 1)
            if state != "DETECT_SEALED":
                flayer = "L0_UNSEALED_RUN"
            elif g in trace_st["retrieved_test_ids"]:
                flayer = "L1_EXACT_ID_REJECTED_IN_JUDGMENT"
            elif g_path in trace_st["inspected_test_files"]:
                flayer = "L1_FILE_INSPECTED_METHOD_MISSED"
            elif g_path in trace_st["retrieved_test_files"]:
                flayer = "L2_FILE_SURFACED_NOT_INSPECTED"
            else:
                flayer = "L2_UNRETRIEVED_FILE_SCOPE_MISS"

            f_key = (snap_key, g_path)
            if f_key not in file_ast_cache:
                file_ast_cache[f_key] = analyze_base_test_file(base_snap, g_path, rgates["conftest_fixtures"])
            f_ast = file_ast_cache[f_key]
            t_info = f_ast["tests"].get(g_sym, {})
            t_patch = patch_bundle["test_patches"].get(g_path, {}).get("patch", "")
            ptags = classify_gold_test_patch(t_patch)
            ext = classify_fn_extractability(
                g_path=g_path,
                g_sym=g_sym,
                t_info=t_info,
                f_prof=f_ast.get("file_profile", {}),
                repo_gates=rgates,
                patch_tags=ptags,
                pr_public_text=pr_public_text,
                empty_pred=prf["empty_prediction"],
                fault_layer=flayer,
            )

            fn_fault_counter[flayer] += 1
            fn_primary_counter[ext["primary_extractability"]] += 1
            for qc in ext["q2_implicit_constraints"]:
                q2_counter[qc] += 1
            for qc in ext["q3_common_sense_rules"]:
                q3_counter[qc] += 1
            for pt in ptags:
                patch_tag_counter[pt] += 1

            fn_analyses.append({
                "gold_id": g,
                "fault_layer": flayer,
                "gold_patch_tags": ptags,
                "base_test_facts": t_info,
                "base_file_profile": f_ast.get("file_profile", {}),
                "extractability": ext,
            })

        fp_analyses = []
        gold_files = {x.split("::", 1)[0] for x in gold_set}
        for fp_id in sorted(pred_set - gold_set):
            fp_path, _ = fp_id.split("::", 1)
            fp_mode = "FP_SAME_GOLD_FILE_WRONG_SIBLING_OR_GRANULARITY" if fp_path in gold_files else "FP_EXTRA_FILE_TRANSITIVE_OR_SPECULATIVE"
            fp_analyses.append({"pred_id": fp_id, "fp_type": fp_mode})

        card = {
            "task_id": tid,
            "repo": repo,
            "pr_id": pr_id,
            "source_kind": "REUSED_SCRAPY_V24" if is_reused else "NEW_MULTIREPO_V24_250K",
            "state": state,
            "stage1_route_precheck": r["stage1_route"],
            "readiness_score": r["readiness_score"],
            "inlined_issue_count": r["inlined_issue_count"],
            "title": enr.get("title", ""),
            "metrics": prf,
            "token_usage": {
                "total_tokens": usage_doc.get("total_tokens"),
                "completed_turn_count": usage_doc.get("completed_turn_count"),
            },
            "forward_trace": {
                "stage1_spec": {k: v for k, v in spec_st.items() if k != "full_spec_text"},
                "stage2_retrieval": {
                    "command_count": trace_st["command_count"],
                    "ti_search_queries": trace_st["ti_search_queries"][:25],
                    "retrieved_test_file_count": len(trace_st["retrieved_test_files"]),
                    "inspected_test_file_count": len(trace_st["inspected_test_files"]),
                    "retrieved_test_id_count": len(trace_st["retrieved_test_ids"]),
                },
                "stage3_judgment": {
                    "fv_commands": trace_st["fv_commands"],
                    "z3_verdicts": trace_st["z3_verdicts"][:20],
                    "intermediate_saves": trace_st["intermediate_saves"],
                },
                "stage4_predicted": sorted(pred_set),
            },
            "gold_testcases": sorted(gold_set),
            "prod_changed_files_reference_only": patch_bundle["prod_files"],
            "repo_implicit_gates": {
                "filterwarnings_error": rgates["filterwarnings_error"],
                "mypy_configured": rgates["mypy_configured"],
                "mypy_untyped_override_count": rgates["mypy_untyped_override_count"],
                "autouse_fixtures": rgates["autouse_fixtures"],
            },
            "fn_backward_localization": fn_analyses,
            "fp_backward_localization": fp_analyses,
        }
        write_json(cards_dir / f"{tid}.json", card)

        task_summaries.append({
            "task_id": tid,
            "repo": repo,
            "pr_id": pr_id,
            "state": state,
            "stage1_route": r["stage1_route"],
            "declared_stage2": spec_st["declared_stage2_route"],
            **prf,
            "total_tokens": usage_doc.get("total_tokens"),
            "turns": usage_doc.get("completed_turn_count"),
        })

    # Aggregate metrics across completed tasks
    pos_tasks = [t for t in task_summaries if t["gold_count"] > 0]
    macro_p = sum(t["precision"] for t in pos_tasks) / len(pos_tasks) if pos_tasks else 0.0
    macro_r = sum(t["recall"] for t in pos_tasks) / len(pos_tasks) if pos_tasks else 0.0
    macro_f1 = sum(t["f1"] for t in pos_tasks) / len(pos_tasks) if pos_tasks else 0.0
    tot_tp = sum(t["tp"] for t in task_summaries)
    tot_fp = sum(t["fp"] for t in task_summaries)
    tot_fn = sum(t["fn"] for t in task_summaries)
    mic_p = tot_tp / (tot_tp + tot_fp) if (tot_tp + tot_fp) else 0.0
    mic_r = tot_tp / (tot_tp + tot_fn) if (tot_tp + tot_fn) else 0.0
    mic_f1 = (2 * mic_p * mic_r / (mic_p + mic_r)) if (mic_p + mic_r) else 0.0

    by_repo_agg = {}
    for repo in sorted({t["repo"] for t in task_summaries}):
        sub = [t for t in task_summaries if t["repo"] == repo]
        sub_pos = [t for t in sub if t["gold_count"] > 0]
        by_repo_agg[repo] = {
            "tasks_analyzed": len(sub),
            "sealed": sum(1 for t in sub if t["state"] == "DETECT_SEALED"),
            "empty_predictions": sum(1 for t in sub_pos if t["empty_prediction"]),
            "macro_precision": round(sum(t["precision"] for t in sub_pos) / len(sub_pos), 4) if sub_pos else 0.0,
            "macro_recall": round(sum(t["recall"] for t in sub_pos) / len(sub_pos), 4) if sub_pos else 0.0,
            "macro_f1": round(sum(t["f1"] for t in sub_pos) / len(sub_pos), 4) if sub_pos else 0.0,
        }

    summary = {
        "generated_at": now_utc(),
        "train_total_expected": len(train_rows),
        "completed_analyzed": completed_count,
        "sealed_count": sum(1 for t in task_summaries if t["state"] == "DETECT_SEALED"),
        "failed_count": sum(1 for t in task_summaries if t["state"] != "DETECT_SEALED"),
        "positive_tasks": len(pos_tasks),
        "empty_prediction_positive_tasks": sum(1 for t in pos_tasks if t["empty_prediction"]),
        "empty_prediction_rate": round(sum(1 for t in pos_tasks if t["empty_prediction"]) / len(pos_tasks), 4) if pos_tasks else 0.0,
        "macro_positive": {
            "precision": round(macro_p, 4),
            "recall": round(macro_r, 4),
            "f1": round(macro_f1, 4),
        },
        "micro_all": {
            "tp": tot_tp,
            "fp": tot_fp,
            "fn": tot_fn,
            "precision": round(mic_p, 4),
            "recall": round(mic_r, 4),
            "f1": round(mic_f1, 4),
        },
        "by_repo": by_repo_agg,
        "fn_fault_layers": dict(fn_fault_counter.most_common()),
        "fn_extractability_sources": dict(fn_primary_counter.most_common()),
        "q2_repo_implicit_breakdown": dict(q2_counter.most_common()),
        "q3_common_sense_breakdown": dict(q3_counter.most_common()),
        "gold_patch_edit_modes": dict(patch_tag_counter.most_common()),
        "tasks": task_summaries,
    }
    write_json(out_dir / "reverse-analysis-summary.json", summary)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--train-run-dir", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/v2.4-train157-baseline-20261204-v1"))
    ap.add_argument("--output-dir", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/sdd-reverse-analysis-train157-20261204-v1"))
    args = ap.parse_args()
    res = run_analysis(args.train_run_dir, args.output_dir)
    print(json.dumps({
        "completed_analyzed": res["completed_analyzed"],
        "train_total_expected": res["train_total_expected"],
        "macro_positive": res["macro_positive"],
        "empty_prediction_rate": res["empty_prediction_rate"],
        "fn_fault_layers": res["fn_fault_layers"],
        "fn_extractability_sources": res["fn_extractability_sources"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
