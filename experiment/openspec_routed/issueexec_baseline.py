"""Full Zero-Execution `IssueExec (Stage-1)` 10-Repository Baseline Orchestrator & Read-Only Adapter.

Adapts ISSTA 2026 `IssueExec` Stage-1 (`RelatedTestRetriever`, `/data2/wangzuohit/IssueExec`) to our
strictly zero-diff, zero-test-execution, dual-model (`deepseek-flash` & `glm-5-3-flash`) 10-repo setting
without modifying any file inside `/data2/wangzuohit/IssueExec` or `full-base-snapshots`:

1. Static `testcase-v1` Test Discovery (`test_functions.json`):
   Enumerates all existing source test functions/methods (`path::Outer.Inner.test_method` or `path::test_fn`)
   using the exact portable AST discovery contract of `sdd-bench/scrapy-sdd/batch/public_detect/contract.py`,
   bypassing `IssueExec`'s empty-`coverage_data` filter and `cli.py`'s `shutil.rmtree(repo_path)`.
2. Full Zero-Execution Domain Knowledge Enhancement (`满血零执行版`):
   - Replaces dynamic `pytest` `coverage_graph` with a deterministic 2-hop Static AST Covered-Entity resolver
     (`file.py::func`, `file.py::Class`, `file.py::Class.method`) over the base snapshot.
   - Extracts `init_commit` and `co_modifications` strictly from ancestor commits `<= base_sha`
     (enforced via explicit `git log <base_sha>` and `git merge-base --is-ancestor <commit> <base_sha>`
     checks so target-PR and post-PR commits can NEVER leak), then runs `IssueExec`'s own
     `domain_knowledge_enhancement` pipeline (`Related Concepts` tokens).
3. Dual-Model OpenAI Responses API Parity:
   Injects an in-memory `ResponsesAPIDecoder` into `issueexec.utils.model` targeting `{base_url}/responses`
   (`deepseek-flash` and `glm-5.3-flash`, `reasoning={"effort": "high"}`, `max_output_tokens=16384`),
   preserving `IssueExec` BM25 Top-200 filtering, batching, and 3-stage validation retry while sealing
   canonical `planning-artifacts/detection-draft.json` and `output/token-usage.json`.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path, PurePosixPath
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import tokenize
from typing import Any
import urllib.error
import urllib.request

from .external_baselines import evaluate_blind93_pair, testcases_to_detection_draft
from .issue_enrichment import load_verified_issue_cache, render_task_markdown
from .model_profiles import (
    CLI_MODEL_PROFILE_CHOICES,
    DEFAULT_MODEL_PROFILE,
    ModelProfileSpec,
    resolve_model_profile,
    resolve_secret_file,
)
from .multirepo_runner import (
    BENCH,
    _api_refusal,
    evaluate_aggregate,
    now_utc,
    read_json,
    sha256_file,
    verify_lock,
    write_json,
)
from .scorer import score_pr_text

DEFAULT_DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1")
DEFAULT_ISSUEEXEC_ROOT = Path("/data2/wangzuohit/IssueExec")
DEFAULT_ISSUEEXEC_PYTHON = DEFAULT_ISSUEEXEC_ROOT / ".venv/bin/python"
DEFAULT_GIT_CACHE_ROOT = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-git-cache")

KNOWN_LOCAL_FULL_GIT_REPOS: dict[str, Path] = {
    "scrapy/scrapy": Path("/data2/wangzuohit/NLPU-data/scrapy-sdd/batch/sources/scrapy"),
    "psf/requests": Path("/data2/wangzuohit/NLPU-experiments/new-repos-closed-pr-20261127-v1/git-cache/psf__requests"),
    "pallets/click": Path("/data2/wangzuohit/NLPU-experiments/ood3-collection-20261204-v1/git-cache/pallets__click"),
}

_PORTABLE_TEST_RE = re.compile(r"(^|/)tests?/|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$", re.I)

UPDATE_NECESSITY_TESTS_PROMPT = """
You are identifying existing repository test functions or methods whose **OWN SOURCE CONTENTS NEED TO BE UPDATED** for the development task described below.

Core distinction (Related vs. Needs Update):
- A test being related to the affected component or worth re-running does NOT mean its source code needs editing.
- Select an existing test ONLY when the task's required behavior, API signature/name, exception/warning contract, mock/patch target, configuration default, or explicit test-maintenance scope invalidates or requires modifying that existing test method's own code/assertions.
- Exclude helpers, fixtures, newly added or deleted tests, and pure moves/renames of a test method itself. Count each parameterized source method once.

Selection rules:
1. Analyze the development task description and compare its required changes against the candidate test functions (their identifiers, docstrings/comments, and historical `Related Concepts` hints).
2. Note that only the enriched candidate representations below are visible in this stage (not full repository source files): base your judgment strictly on the supplied candidate metadata without trying to reconstruct unseen source lines from memory, and conclude promptly.
3. Select ONLY from the exact test identifiers listed under `### Test Functions ###` below (up to {max_tests} tests if needed; typically only the specific existing tests whose contents must change).
4. If NO existing candidate test functions require source-content updates for this task, return an empty code block (` ```\\n``` `).

### Development Task Description ###
{problem_statement}

### Test Functions ###
{test_functions}

Return ONLY the selected existing test functions wrapped in triple backticks:
```
test_path_1::TestClass.test_method_1
test_path_2::test_function_2
```

Requirements:
- Output must be wrapped in triple backticks
- Copy test identifiers CHARACTER-FOR-CHARACTER from `### Test Functions ###` (format: `file_path::qualified_name`)
- Output an empty triple-backtick block if zero existing tests require updates
- No numbering, bullets, explanations, or extra text
"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _extract_nearby_comments(lines: list[str], func_line_zero_based: int) -> str:
    comments: list[str] = []
    for i in range(max(0, func_line_zero_based - 3), func_line_zero_based):
        line = lines[i].strip()
        if line.startswith("#"):
            comments.append(line[1:].strip())
    for i in range(func_line_zero_based + 1, min(len(lines), func_line_zero_based + 5)):
        line = lines[i].strip()
        if line.startswith("#"):
            comments.append(line[1:].strip())
        elif line and not line.startswith('"""') and not line.startswith("'''"):
            break
    return " | ".join(c for c in comments if c)


def extract_static_testcase_inventory(base_snapshot_dir: Path) -> list[dict[str, Any]]:
    """Extract all `testcase-v1` test definitions in `IssueExec` `test_functions` schema (0 execution)."""
    root = base_snapshot_dir.resolve()
    records: list[dict[str, Any]] = []

    for py_file in sorted(root.rglob("*.py")):
        if py_file.is_symlink():
            continue
        rel = py_file.relative_to(root).as_posix()
        if ".git" in PurePosixPath(rel).parts or "__pycache__" in PurePosixPath(rel).parts:
            continue
        if not _PORTABLE_TEST_RE.search(rel):
            continue
        if any(p.is_symlink() for p in py_file.parents if p != root and p.is_relative_to(root)):
            continue
        try:
            with tokenize.open(py_file) as stream:
                source = stream.read()
            tree = ast.parse(source)
        except (OSError, UnicodeError, SyntaxError):
            continue

        lines = source.splitlines()
        counts: Counter[str] = Counter()
        collected: list[tuple[str, tuple[str, ...], ast.FunctionDef | ast.AsyncFunctionDef]] = []

        def visit(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    visit(node.body, (*scope, node.name))
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    decorators = [
                        ast.unparse(d.func if isinstance(d, ast.Call) else d).split(".")[-1]
                        for d in node.decorator_list
                    ]
                    if node.name.startswith("test") and not any(d in {"fixture", "fixturefunc"} for d in decorators):
                        qual = ".".join((*scope, node.name))
                        counts[qual] += 1
                        collected.append((qual, scope, node))

        visit(tree.body)
        for qual, scope, node in collected:
            if counts[qual] != 1:
                continue
            try:
                seg = ast.get_source_segment(source, node) or ""
            except Exception:
                seg = ""
            doc = ast.get_docstring(node) or ""
            comments = _extract_nearby_comments(lines, max(0, node.lineno - 1))
            records.append({
                "name": f"{rel}::{qual}",
                "code": seg,
                "comments": comments,
                "docstring": doc if doc else comments,
                "line_number": int(node.lineno),
                "file_path": rel,
                "class_name": ".".join(scope) if scope else None,
                "method_name": node.name,
            })
    return records


def build_static_ast_covered_entities(
    base_snapshot_dir: Path,
    candidate_tests: list[dict[str, Any]],
    *,
    max_entities_per_test: int = 40,
) -> dict[str, dict[str, list[str]]]:
    """Build 2-hop Static AST Covered Entities (`{test_id: {'nodes': ['file.py::Entity', ...], 'edges': []}}`).

    Replaces dynamic `pytest` `coverage_graph` strictly via static AST import + symbol + call analysis
    over `base_snapshot_dir` without importing or executing any repository code.
    """
    root = base_snapshot_dir.resolve()
    if not candidate_tests:
        return {}

    # 1. Index module paths (`pkg.mod` -> `pkg/mod.py`) across snapshot without parsing every file upfront.
    mod_to_rel: dict[str, str] = {}
    for py_file in root.rglob("*.py"):
        if py_file.is_symlink():
            continue
        rel = py_file.relative_to(root).as_posix()
        parts = PurePosixPath(rel).parts
        if ".git" in parts or "__pycache__" in parts:
            continue
        if parts[-1] == "__init__.py":
            dotted = ".".join(parts[:-1])
        else:
            dotted = ".".join((*parts[:-1], parts[-1][:-3]))
        if dotted:
            mod_to_rel[dotted] = rel
            # Also support `src.<pkg>` layout stripped prefix
            if parts[0] in ("src", "lib") and len(parts) > 1:
                stripped = ".".join(dotted.split(".")[1:])
                if stripped and stripped not in mod_to_rel:
                    mod_to_rel[stripped] = rel

    parsed_file_cache: dict[str, dict[str, Any]] = {}

    def parse_rel_file(rel_path: str) -> dict[str, Any]:
        if rel_path in parsed_file_cache:
            return parsed_file_cache[rel_path]
        info: dict[str, Any] = {
            "top_funcs": {},       # name -> ast.FunctionDef
            "classes": {},         # ClassName -> {"node": ClassDef, "methods": {mname: FunctionDef}, "bases": [str]}
            "imports": {},         # local_alias -> (target_rel_file | None, exported_symbol | None)
        }
        full_p = root / rel_path
        try:
            with tokenize.open(full_p) as stream:
                src = stream.read()
            tree = ast.parse(src)
        except Exception:
            parsed_file_cache[rel_path] = info
            return info

        cur_parts = PurePosixPath(rel_path).parts[:-1]

        def resolve_mod(mod_name: str | None, level: int) -> str | None:
            base_parts = list(cur_parts)
            if level > 0:
                trim = level - 1
                if trim <= len(base_parts):
                    base_parts = base_parts[: len(base_parts) - trim]
                else:
                    base_parts = []
                cand = ".".join([*base_parts, *(mod_name.split(".") if mod_name else [])])
            else:
                cand = mod_name or ""
            if cand in mod_to_rel:
                return mod_to_rel[cand]
            return None

        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    as_name = alias.asname or alias.name.split(".")[0]
                    t_rel = resolve_mod(alias.name, 0)
                    info["imports"][as_name] = (t_rel, None)
            elif isinstance(node, ast.ImportFrom):
                base_rel = resolve_mod(node.module, node.level)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    as_name = alias.asname or alias.name
                    sub_mod = (
                        f"{node.module}.{alias.name}"
                        if (node.module and node.level == 0)
                        else alias.name
                    )
                    if node.level > 0:
                        sub_rel = resolve_mod(
                            f"{node.module}.{alias.name}" if node.module else alias.name,
                            node.level,
                        )
                    else:
                        sub_rel = mod_to_rel.get(sub_mod)
                    if sub_rel is not None:
                        info["imports"][as_name] = (sub_rel, None)
                    else:
                        info["imports"][as_name] = (base_rel, alias.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                info["top_funcs"][node.name] = node
            elif isinstance(node, ast.ClassDef):
                methods: dict[str, ast.AST] = {}
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        methods[item.name] = item
                bases = []
                for b in node.bases:
                    if isinstance(b, ast.Name):
                        bases.append(b.id)
                    elif isinstance(b, ast.Attribute):
                        bases.append(b.attr)
                info["classes"][node.name] = {"node": node, "methods": methods, "bases": bases}

        parsed_file_cache[rel_path] = info
        return info

    def extract_called_names_and_attrs(fn_node: ast.AST) -> tuple[set[str], set[tuple[str | None, str]]]:
        names: set[str] = set()
        attrs: set[tuple[str | None, str]] = set()
        for sub in ast.walk(fn_node):
            if isinstance(sub, ast.Call):
                f = sub.func
                if isinstance(f, ast.Name):
                    names.add(f.id)
                elif isinstance(f, ast.Attribute):
                    recv = f.value.id if isinstance(f.value, ast.Name) else None
                    attrs.add((recv, f.attr))
            elif isinstance(sub, ast.Name):
                names.add(sub.id)
            elif isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name):
                attrs.add((sub.value.id, sub.attr))
        return names, attrs

    def resolve_one_hop(rel_file: str, fn_node: ast.AST, enclosing_cls: str | None = None) -> list[tuple[str, str, ast.AST | None, str | None]]:
        """Return list of `(target_rel_file, entity_id, target_ast_node, target_enclosing_cls)`."""
        f_info = parse_rel_file(rel_file)
        names, attrs = extract_called_names_and_attrs(fn_node)
        found: list[tuple[str, str, ast.AST | None, str | None]] = []

        # Same-class / base-class `self.foo` calls
        if enclosing_cls and enclosing_cls in f_info["classes"]:
            cls_entry = f_info["classes"][enclosing_cls]
            for recv, attr in attrs:
                if recv in ("self", "cls", enclosing_cls) and attr in cls_entry["methods"]:
                    found.append((rel_file, f"{rel_file}::{enclosing_cls}.{attr}", cls_entry["methods"][attr], enclosing_cls))

        # Same-file functions & classes
        for nm in names:
            if nm in f_info["top_funcs"]:
                found.append((rel_file, f"{rel_file}::{nm}", f_info["top_funcs"][nm], None))
            elif nm in f_info["classes"]:
                c_ent = f_info["classes"][nm]
                found.append((rel_file, f"{rel_file}::{nm}", c_ent["node"], nm))
                if "__init__" in c_ent["methods"]:
                    found.append((rel_file, f"{rel_file}::{nm}.__init__", c_ent["methods"]["__init__"], nm))

        # Imported symbols & module.attr calls
        for nm in names:
            if nm in f_info["imports"]:
                t_rel, sym = f_info["imports"][nm]
                if t_rel and sym:
                    t_info = parse_rel_file(t_rel)
                    if sym in t_info["top_funcs"]:
                        found.append((t_rel, f"{t_rel}::{sym}", t_info["top_funcs"][sym], None))
                    elif sym in t_info["classes"]:
                        c_ent = t_info["classes"][sym]
                        found.append((t_rel, f"{t_rel}::{sym}", c_ent["node"], sym))
                        if "__init__" in c_ent["methods"]:
                            found.append((t_rel, f"{t_rel}::{sym}.__init__", c_ent["methods"]["__init__"], sym))
                        for _, attr in attrs:
                            if attr in c_ent["methods"]:
                                found.append((t_rel, f"{t_rel}::{sym}.{attr}", c_ent["methods"][attr], sym))

        for recv, attr in attrs:
            if recv and recv in f_info["imports"]:
                t_rel, sym = f_info["imports"][recv]
                if t_rel and sym is None:
                    t_info = parse_rel_file(t_rel)
                    if attr in t_info["top_funcs"]:
                        found.append((t_rel, f"{t_rel}::{attr}", t_info["top_funcs"][attr], None))
                    elif attr in t_info["classes"]:
                        c_ent = t_info["classes"][attr]
                        found.append((t_rel, f"{t_rel}::{attr}", c_ent["node"], attr))
                        if "__init__" in c_ent["methods"]:
                            found.append((t_rel, f"{t_rel}::{attr}.__init__", c_ent["methods"]["__init__"], attr))
                elif t_rel and sym:
                    t_info = parse_rel_file(t_rel)
                    if sym in t_info["classes"] and attr in t_info["classes"][sym]["methods"]:
                        found.append((t_rel, f"{t_rel}::{sym}.{attr}", t_info["classes"][sym]["methods"][attr], sym))

        return found

    coverage_map: dict[str, dict[str, list[str]]] = {}
    for tf in candidate_tests:
        test_id = tf["name"]
        rel_file = tf["file_path"]
        cls_name = tf.get("class_name")
        top_cls = cls_name.split(".")[0] if cls_name else None
        method_name = tf["method_name"]

        f_info = parse_rel_file(rel_file)
        fn_node: ast.AST | None = None
        if top_cls and top_cls in f_info["classes"]:
            fn_node = f_info["classes"][top_cls]["methods"].get(method_name)
        elif method_name in f_info["top_funcs"]:
            fn_node = f_info["top_funcs"][method_name]
        if fn_node is None and tf.get("code"):
            try:
                fn_node = ast.parse(tf["code"])
            except SyntaxError:
                fn_node = None

        nodes_ordered: list[str] = []
        seen_ids: set[str] = set()
        if fn_node is not None:
            hop1 = resolve_one_hop(rel_file, fn_node, top_cls)
            hop2_queue: list[tuple[str, ast.AST, str | None]] = []
            for t_rel, ent_id, t_node, t_cls in hop1:
                if ent_id != test_id and ent_id not in seen_ids:
                    seen_ids.add(ent_id)
                    nodes_ordered.append(ent_id)
                    if t_node is not None and len(hop2_queue) < 16:
                        hop2_queue.append((t_rel, t_node, t_cls))
                if len(nodes_ordered) >= max_entities_per_test:
                    break
            if len(nodes_ordered) < max_entities_per_test:
                for t_rel, t_node, t_cls in hop2_queue:
                    for _, ent_id2, _, _ in resolve_one_hop(t_rel, t_node, t_cls):
                        if ent_id2 != test_id and ent_id2 not in seen_ids:
                            seen_ids.add(ent_id2)
                            nodes_ordered.append(ent_id2)
                            if len(nodes_ordered) >= max_entities_per_test:
                                break
                    if len(nodes_ordered) >= max_entities_per_test:
                        break

        coverage_map[test_id] = {"nodes": nodes_ordered, "edges": []}
    return coverage_map


def _install_issueexec_runtime_shims(issueexec_root: Path = DEFAULT_ISSUEEXEC_ROOT) -> None:
    """Register harmless shims for dead top-level imports (`datasets`, `transformers`) and offline token count."""
    import types

    venv_site = issueexec_root / ".venv/lib/python3.12/site-packages"
    if venv_site.is_dir() and str(venv_site) not in sys.path:
        sys.path.append(str(venv_site))
    if str(issueexec_root) not in sys.path:
        sys.path.insert(0, str(issueexec_root))

    if "datasets" not in sys.modules:
        ds_stub = types.ModuleType("datasets")
        ds_stub.load_dataset = None  # type: ignore[attr-defined]
        ds_stub.load_from_disk = None  # type: ignore[attr-defined]
        sys.modules["datasets"] = ds_stub
    if "transformers" not in sys.modules:
        sys.modules["transformers"] = types.ModuleType("transformers")


def _offline_num_tokens_from_messages(message: Any, model: str = "gpt-4o") -> int:
    """Fast, deterministic offline token estimator avoiding Azure `openaipublic.blob.core.windows.net` stalls."""
    if isinstance(message, list):
        text = "\n".join(str(m.get("content", "")) if isinstance(m, dict) else str(m) for m in message)
    else:
        text = str(message)
    # Conservative char+identifier token estimate (~3.2 UTF-8 bytes/token + 30% DeepSeek safety margin)
    approx = max(1, int(len(text.encode("utf-8")) / 3.2))
    if "deepseek" in model.lower():
        approx = int(approx * 1.3)
    return approx


def _patch_issueexec_offline_tokenizer() -> None:
    import issueexec.utils.api_requests as ie_api

    ie_api.num_tokens_from_messages = _offline_num_tokens_from_messages


def _load_issueexec_modules(issueexec_root: Path = DEFAULT_ISSUEEXEC_ROOT) -> tuple[Any, Any]:
    """Load `collect_historical_info` and `domain_knowledge_enhancement` from `/data2/wangzuohit/IssueExec`."""
    _install_issueexec_runtime_shims(issueexec_root)
    utils_dir = issueexec_root / "issueexec/utils"
    hist_path = utils_dir / "collect_historical_info.py"
    enh_path = utils_dir / "domain_knowledge_enhancement.py"
    if not hist_path.is_file() or not enh_path.is_file():
        raise FileNotFoundError(f"Missing IssueExec utils under {utils_dir}")

    spec_h = importlib.util.spec_from_file_location("_ie_collect_hist", hist_path)
    assert spec_h and spec_h.loader
    mod_h = importlib.util.module_from_spec(spec_h)
    spec_h.loader.exec_module(mod_h)

    spec_e = importlib.util.spec_from_file_location("_ie_dk_enh", enh_path)
    assert spec_e and spec_e.loader
    mod_e = importlib.util.module_from_spec(spec_e)
    spec_e.loader.exec_module(mod_e)
    return mod_h, mod_e


def ensure_ten_repo_git_cache(
    *,
    data_root: Path = DEFAULT_DATA_ROOT,
    git_cache_root: Path = DEFAULT_GIT_CACHE_ROOT,
    splits: tuple[str, ...] = ("dev", "id_test", "ood_test"),
) -> dict[str, Path]:
    """Ensure local bare/full git repositories exist for all required `(repo, base_sha)` commits (0 LLM calls)."""
    split_manifest = read_json(data_root / "split-manifest.json")
    needed: dict[str, set[str]] = defaultdict(set)
    for r in split_manifest["records"]:
        if r["active"] and r["split"] in splits:
            needed[r["repo"]].add(r["base_sha"])

    git_cache_root.mkdir(parents=True, exist_ok=True)
    resolved: dict[str, Path] = {}

    def has_all_commits(git_dir: Path, shas: set[str]) -> bool:
        if not git_dir.exists():
            return False
        sh = subprocess.run(
            ["git", "-C", str(git_dir), "rev-parse", "--is-shallow-repository"],
            capture_output=True,
            text=True,
        )
        if sh.returncode != 0 or sh.stdout.strip() != "false":
            return False
        prom = subprocess.run(
            ["git", "-C", str(git_dir), "config", "--get", "remote.origin.promisor"],
            capture_output=True,
            text=True,
        )
        if prom.returncode == 0 and prom.stdout.strip().lower() == "true":
            return False
        for s in shas:
            chk = subprocess.run(
                ["git", "-C", str(git_dir), "cat-file", "-t", f"{s}^{{commit}}"],
                capture_output=True,
                text=True,
            )
            if chk.returncode != 0 or chk.stdout.strip() != "commit":
                return False
        return True

    for repo, shas in sorted(needed.items()):
        known = KNOWN_LOCAL_FULL_GIT_REPOS.get(repo)
        if known is not None and has_all_commits(known, shas):
            print(f"[git-cache] reusing local full repo for {repo}: {known}", flush=True)
            resolved[repo] = known
            continue

        target_bare = git_cache_root / f"{repo.replace('/', '__')}.git"
        if not has_all_commits(target_bare, shas):
            if target_bare.exists():
                shutil.rmtree(target_bare)
            print(f"[git-cache] cloning full bare history for {repo} -> {target_bare} ...", flush=True)
            subprocess.run(
                [
                    "git", "clone", "--bare",
                    f"https://github.com/{repo}.git", str(target_bare),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=1800,
            )
            missing = [
                s for s in sorted(shas)
                if subprocess.run(
                    ["git", "-C", str(target_bare), "cat-file", "-t", f"{s}^{{commit}}"],
                    capture_output=True,
                    text=True,
                ).returncode != 0
            ]
            if missing:
                subprocess.run(
                    ["git", "-C", str(target_bare), "fetch", "origin", *missing],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            subprocess.run(
                ["git", "-C", str(target_bare), "commit-graph", "write", "--reachable", "--changed-paths"],
                check=False,
                capture_output=True,
                text=True,
                timeout=300,
            )
            assert has_all_commits(target_bare, shas), f"Git cache missing required base_shas for {repo}"
            print(f"[git-cache] ready: {repo} ({len(shas)} base_shas verified)", flush=True)
        else:
            print(f"[git-cache] cached bare repo verified for {repo}: {target_bare}", flush=True)
        resolved[repo] = target_bare
    return resolved


class BaseCommitScopedDomainKnowledgeCollector:
    """Strictly `<= base_sha` historical commit & co-modification domain-knowledge extractor.

    Guarantees mathematically zero temporal leakage:
    - Every `git log` command is explicitly anchored at `base_sha` (NEVER `HEAD` or branch tips).
    - Every analyzed commit is verified via `git merge-base --is-ancestor <commit> <base_sha>`.
    - Uses `IssueExec`'s exact `CommitAnalyzer`, `PythonEntityExtractor`, and `domain_knowledge_enhancement`
      rules (`is_low_quality_commit`, `extract_code_entities`, `compute_tau`, `filter_co_modifications`,
      `filter_overlapping_tokens`).
    """

    _DIFF_FILE_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
    _DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

    def __init__(
        self,
        *,
        git_repo_path: Path,
        base_sha: str,
        mod_hist: Any,
        mod_enh: Any,
        max_commits_per_file: int = 50,
        logger: logging.Logger | None = None,
    ) -> None:
        self.git_repo_path = git_repo_path
        self.base_sha = base_sha
        self.mod_hist = mod_hist
        self.mod_enh = mod_enh
        self.max_commits_per_file = max_commits_per_file
        self.logger = logger or logging.getLogger("issueexec_dk")
        self._file_log_cache: dict[str, list[dict[str, Any]]] = {}
        self._commit_diff_cache: dict[str, dict[str, list[tuple[int, int]]]] = {}
        self._blob_entities_cache: dict[tuple[str, str], dict[int, str]] = {}
        self._ancestor_verified: set[str] = set()

    def _assert_ancestor_of_base(self, commit_hash: str) -> None:
        if commit_hash in self._ancestor_verified:
            return
        chk = subprocess.run(
            ["git", "-C", str(self.git_repo_path), "merge-base", "--is-ancestor", commit_hash, self.base_sha],
            capture_output=True,
            text=True,
        )
        if chk.returncode != 0:
            raise AssertionError(
                f"TEMPORAL LEAKAGE BLOCKED: commit {commit_hash} is NOT an ancestor of base_sha {self.base_sha}"
            )
        self._ancestor_verified.add(commit_hash)

    def _get_file_commits_up_to_base(self, rel_file: str) -> list[dict[str, Any]]:
        if rel_file in self._file_log_cache:
            return self._file_log_cache[rel_file]
        res = subprocess.run(
            [
                "git", "-C", str(self.git_repo_path), "log", self.base_sha,
                f"-n{self.max_commits_per_file}", "--no-merges",
                "--format=%H|%at|%s", "--", rel_file,
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if res.returncode != 0:
            self._file_log_cache[rel_file] = []
            return []

        CommitAnalyzer = self.mod_hist.CommitAnalyzer
        commits: list[dict[str, Any]] = []
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("|", 2)
            if len(parts) != 3:
                continue
            c_hash, ts, msg = parts
            self._assert_ancestor_of_base(c_hash)
            if CommitAnalyzer.should_skip_commit(msg):
                continue
            commits.append({
                "commit_hash": c_hash,
                "timestamp": datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "commit_message": msg,
                "commit_type": CommitAnalyzer.extract_commit_type(msg),
            })
        self._file_log_cache[rel_file] = commits
        return commits

    def _find_init_commit_up_to_base(self, rel_file: str, method_name: str) -> dict[str, Any] | None:
        # Note: never combine `--reverse` with `-n1` in `git log`, as `-n1` truncates BEFORE reversing!
        res = subprocess.run(
            [
                "git", "-C", str(self.git_repo_path), "log", self.base_sha,
                "-S", f"def {method_name}", "--reverse",
                "--format=%H|%at|%s", "--", rel_file,
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        first_line = res.stdout.strip().splitlines()[0]
        parts = first_line.split("|", 2)
        if len(parts) != 3:
            return None
        c_hash, ts, msg = parts
        self._assert_ancestor_of_base(c_hash)
        return {
            "commit_hash": c_hash,
            "timestamp": datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "commit_message": msg,
        }

    def _get_commit_py_hunks(self, commit_hash: str) -> dict[str, list[tuple[int, int]]]:
        if commit_hash in self._commit_diff_cache:
            return self._commit_diff_cache[commit_hash]
        self._assert_ancestor_of_base(commit_hash)
        # First check changed file count quickly to skip giant tree-wide reformatting commits (> 40 files)
        names_res = subprocess.run(
            ["git", "-C", str(self.git_repo_path), "diff-tree", "--no-commit-id", "--name-only", "-r", commit_hash],
            capture_output=True,
            text=True,
            timeout=60,
        )
        changed_files = [ln.strip() for ln in names_res.stdout.splitlines() if ln.strip()]
        if not changed_files or len(changed_files) > 40:
            self._commit_diff_cache[commit_hash] = {}
            return {}
        py_files = [f for f in changed_files if f.endswith(".py")]
        if not py_files:
            self._commit_diff_cache[commit_hash] = {}
            return {}

        diff_res = subprocess.run(
            ["git", "-C", str(self.git_repo_path), "show", "--format=", "--unified=0", commit_hash, "--", *py_files],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
        )
        hunks: dict[str, list[tuple[int, int]]] = defaultdict(list)
        cur_file: str | None = None
        for line in diff_res.stdout.splitlines():
            m_file = self._DIFF_FILE_RE.match(line)
            if m_file:
                cur_file = m_file.group(2)
                continue
            if cur_file and line.startswith("@@"):
                m_hunk = self._DIFF_HUNK_RE.match(line)
                if m_hunk:
                    start = int(m_hunk.group(1))
                    cnt = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
                    end = start + max(1, cnt) - 1
                    hunks[cur_file].append((start, end))
        parsed = dict(hunks)
        self._commit_diff_cache[commit_hash] = parsed
        return parsed

    def _get_entities_at_commit(self, commit_hash: str, rel_file: str) -> dict[int, str]:
        key = (commit_hash, rel_file)
        if key in self._blob_entities_cache:
            return self._blob_entities_cache[key]
        self._assert_ancestor_of_base(commit_hash)
        show_res = subprocess.run(
            ["git", "-C", str(self.git_repo_path), "show", f"{commit_hash}:{rel_file}"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
        )
        if show_res.returncode != 0:
            self._blob_entities_cache[key] = {}
            return {}
        entities = self.mod_hist.PythonEntityExtractor.parse_source(show_res.stdout)
        self._blob_entities_cache[key] = entities
        return entities

    def collect_tokens_for_tests(
        self,
        test_functions: list[str],
        static_coverage_graph: dict[str, dict[str, list[str]]],
        *,
        min_tau: int = 2,
    ) -> list[dict[str, Any]]:
        """Return `IssueExec` `--domain_knowledge_path` list: `[{'test_func': ..., 'domain_knowledge_tokens': [...]}]`."""
        Extractor = self.mod_hist.PythonEntityExtractor
        out_records: list[dict[str, Any]] = []

        for test_func in test_functions:
            test_file = test_func.split("::", 1)[0]
            method_name = test_func.split("::")[-1].split(".")[-1]
            covered_entities = static_coverage_graph.get(test_func, {}).get("nodes", [])
            covered_set = set(covered_entities)
            covered_files = {e.split("::", 1)[0] for e in covered_entities if "::" in e}

            init_commit = self._find_init_commit_up_to_base(test_file, method_name)
            file_commits = self._get_file_commits_up_to_base(test_file)

            co_occurrence_timeline: dict[str, dict[str, Any]] = {}
            co_modifications: list[dict[str, Any]] = []

            if covered_files and file_commits:
                first_time = file_commits[-1]["timestamp"]
                for c_info in file_commits:
                    c_hash = c_info["commit_hash"]
                    hunks = self._get_commit_py_hunks(c_hash)
                    if not hunks:
                        continue
                    relevant_cov_files = [f for f in hunks if f in covered_files]
                    if not relevant_cov_files:
                        continue

                    modified_cov_entities: set[str] = set()
                    for c_file in relevant_cov_files:
                        ent_map = self._get_entities_at_commit(c_hash, c_file)
                        if not ent_map:
                            continue
                        for start_ln, end_ln in hunks[c_file]:
                            for ln in (start_ln, end_ln):
                                ent_name = Extractor.find_entity_at_line(ent_map, ln)
                                if ent_name:
                                    full_ent = f"{c_file}::{ent_name}"
                                    if full_ent in covered_set:
                                        modified_cov_entities.add(full_ent)

                    if modified_cov_entities:
                        co_modifications.append({
                            "commit_hash": c_hash,
                            "timestamp": c_info["timestamp"],
                            "modified_entities": sorted(modified_cov_entities | {test_func}),
                            "commit_message": c_info["commit_message"],
                            "commit_type": c_info["commit_type"],
                        })
                        for ent in modified_cov_entities:
                            if ent not in co_occurrence_timeline:
                                co_occurrence_timeline[ent] = {
                                    "first_co_modification": c_info["timestamp"],
                                    "is_initial_coverage": c_info["timestamp"] == first_time,
                                    "co_modification_count": 0,
                                }
                            co_occurrence_timeline[ent]["co_modification_count"] += 1

            hist_info = {
                "test_function": test_func,
                "covered_entities": covered_entities,
                "init_commit": init_commit,
                "co_modifications": co_modifications,
                "co_occurrence_timeline": co_occurrence_timeline,
            }

            candidate_tokens: list[str] = []
            if init_commit:
                msg = init_commit.get("commit_message", "")
                if msg and not self.mod_enh.is_low_quality_commit(msg, self.logger):
                    candidate_tokens.extend(self.mod_enh.extract_code_entities(msg, "init_commit", self.logger))

            co_mod_dict = self.mod_enh.get_co_modification_dict(test_func, hist_info)
            if co_mod_dict:
                tau = self.mod_enh.compute_tau(co_mod_dict, min_tau, False, self.logger)
                filtered_co = self.mod_enh.filter_co_modifications(co_mod_dict, tau, self.logger)
                for entity in filtered_co:
                    candidate_tokens.extend(self.mod_enh.extract_code_entities(entity, "co_modify", self.logger))

            deduped: list[str] = []
            seen_tok: set[str] = set()
            for tok in candidate_tokens:
                if tok not in seen_tok:
                    seen_tok.add(tok)
                    deduped.append(tok)
            final_tokens = self.mod_enh.filter_overlapping_tokens(deduped, test_func, self.logger)
            if final_tokens:
                out_records.append({
                    "test_func": test_func,
                    "domain_knowledge_tokens": final_tokens,
                })
        return out_records


def sanitize_issueexec_parsed_lines(raw_output: str, parsed_lines: list[str]) -> list[str]:
    """Ensure an empty fenced code block (` ```\\n``` `) yields `[]` instead of `['```']` in IssueExec."""
    blocks = re.findall(r"```(?:[a-zA-Z0-9_-]+)?\s*(.*?)\s*```", raw_output or "", flags=re.DOTALL)
    if blocks and all(not b.strip() for b in blocks):
        return []
    return [
        ln.strip()
        for ln in (parsed_lines or [])
        if isinstance(ln, str) and ln.strip() and not ln.strip().startswith("```")
    ]


def parse_responses_api_output_text(response_doc: dict[str, Any]) -> str:
    """Extract assistant `output_text` from a COMPLETED OpenAI-compatible `/responses` payload."""
    status = response_doc.get("status")
    if status != "completed":
        raise ValueError(
            f"RESPONSES_API_NOT_COMPLETED: status={status!r}, "
            f"incomplete_details={response_doc.get('incomplete_details')!r}"
        )
    output = response_doc.get("output")
    if not isinstance(output, list):
        raise ValueError("RESPONSES_API_MISSING_OUTPUT_LIST")
    chunks: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message" and item.get("role", "assistant") == "assistant":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                    if isinstance(part.get("text"), str):
                        chunks.append(part["text"])
    return "".join(chunks)


def _decode_responses_body_or_sse_lines(lines_iter: Any) -> dict[str, Any]:
    """Decode either an SSE (`text/event-stream`) `/responses` stream or a plain JSON `/responses` body."""
    raw_lines: list[str] = []
    terminal_response: dict[str, Any] | None = None
    for raw in lines_iter:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        raw_lines.append(line)
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        data_str = stripped[5:].strip()
        if not data_str or data_str == "[DONE]":
            continue
        evt = json.loads(data_str)
        evt_type = evt.get("type", "")
        if evt_type in ("response.completed", "response.incomplete", "response.failed") and isinstance(evt.get("response"), dict):
            terminal_response = evt["response"]
        elif evt_type == "error":
            raise ValueError(f"RESPONSES_SSE_ERROR: {evt}")
    if terminal_response is not None:
        return terminal_response
    joined = "".join(raw_lines).strip()
    if joined.startswith("{"):
        return json.loads(joined)
    raise ValueError(f"RESPONSES_SSE_MISSING_TERMINAL_EVENT: tail={raw_lines[-5:]!r}")


def call_responses_api(
    *,
    spec: ModelProfileSpec,
    api_key: str,
    prompt_text: str,
    max_output_tokens: int = 65536,
    timeout_seconds: int = 120,
    max_retries: int = 8,
) -> dict[str, Any]:
    """Send one SSE-streamed POST request to `{spec.base_url}/responses` with high reasoning effort and full token telemetry."""
    endpoint = f"{spec.base_url.rstrip('/')}/responses"
    eff_max_out = max_output_tokens
    eff_effort = spec.reasoning_effort
    last_err: Exception | None = None

    for attempt in range(1, max_retries + 1):
        payload = {
            "model": spec.model_slug,
            "reasoning": {"effort": eff_effort},
            "max_output_tokens": eff_max_out,
            "input": prompt_text,
            "store": False,
            "tools": [],
            "stream": True,
        }
        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body_bytes,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
                "User-Agent": "sdd-bench-issueexec-stage1/1.1",
            },
            method="POST",
        )
        try:
            with urllib.request.build_opener(_NoRedirect()).open(req, timeout=min(timeout_seconds, 120)) as resp:
                doc = _decode_responses_body_or_sse_lines(resp)
            text = parse_responses_api_output_text(doc)
            usage = doc.get("usage") or {}
            in_tok = int(usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0)
            out_tok = int(usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0)
            tot_tok = int(usage.get("total_tokens", in_tok + out_tok) or (in_tok + out_tok))
            in_details = usage.get("input_tokens_details") or {}
            out_details = usage.get("output_tokens_details") or {}
            cached_tok = int(in_details.get("cached_tokens", usage.get("prompt_cache_hit_tokens", 0)) or 0)
            reasoning_tok = int(out_details.get("reasoning_tokens", 0) or 0)
            return {
                "response_text": text,
                "response_id": doc.get("id"),
                "returned_model": doc.get("model"),
                "status": doc.get("status"),
                "usage": {
                    "prompt_tokens": in_tok,
                    "completion_tokens": out_tok,
                    "total_tokens": tot_tok,
                    "cached_input_tokens": cached_tok,
                    "reasoning_output_tokens": reasoning_tok,
                },
            }
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 400 and eff_max_out > 32768 and "max_output_tokens" in err_body:
                eff_max_out = 32768
                last_err = RuntimeError(f"Stepping down max_output_tokens to 32768 after 400: {err_body[:300]}")
                continue
            if _api_refusal(err_body, spec.profile_name) or exc.code in (400, 401, 403):
                raise RuntimeError(f"API_HTTP_{exc.code}: {err_body[:1000]}") from exc
            last_err = RuntimeError(f"API_HTTP_{exc.code}: {err_body[:600]}")
            if attempt < max_retries:
                if exc.code == 429:
                    time.sleep(min(75.0, 6.0 * (1.8 ** (attempt - 1))) + (attempt * 1.3))
                else:
                    time.sleep(min(30.0, 4.0 * attempt))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_err = exc
            err_s = str(exc)
            if "RESPONSES_API_NOT_COMPLETED" in err_s and "max_output_tokens" in err_s:
                if eff_effort == "high":
                    eff_effort = "medium"
                elif eff_effort == "medium":
                    eff_effort = "low"
                if attempt < max_retries:
                    time.sleep(2.0)
                continue
            if attempt < max_retries:
                time.sleep(min(30.0, 4.0 * attempt))

    raise RuntimeError(f"Responses API failed after {max_retries} attempts: {last_err}")


def prepare_issueexec_split_run(
    *,
    data_root: Path,
    split_name: str,
    output_dir: Path,
    subset_mode: str = "active",
    model_profile: str = DEFAULT_MODEL_PROFILE,
    prompt_mode: str = "update_necessity",
    top_n: int = 20,
    issueexec_root: Path = DEFAULT_ISSUEEXEC_ROOT,
    git_cache_root: Path = DEFAULT_GIT_CACHE_ROOT,
    task_ids: set[str] | None = None,
    task_limit: int | None = None,
) -> dict[str, Any]:
    """Prepare offline zero-execution `IssueExec (Stage-1)` artifacts (static tests + AST call graph + `<= base_sha` DK)."""
    if prompt_mode not in {"update_necessity", "original_top5"}:
        raise ValueError(f"Unsupported prompt_mode: {prompt_mode!r}")
    if subset_mode not in {"active", "negative", "full"}:
        raise ValueError(f"Unsupported subset_mode: {subset_mode!r}")
    if output_dir.exists():
        raise ValueError(f"Output directory already exists: {output_dir}")
    assert (issueexec_root / "issueexec/localizer.py").is_file(), f"Missing IssueExec at {issueexec_root}"
    assert DEFAULT_ISSUEEXEC_PYTHON.is_file(), f"Missing IssueExec venv python at {DEFAULT_ISSUEEXEC_PYTHON}"

    spec = resolve_model_profile(model_profile)
    split_manifest = read_json(data_root / "split-manifest.json")
    issue_cache = load_verified_issue_cache(data_root / "ten-repo-enriched-prs.jsonl")

    rows = [
        r for r in split_manifest["records"]
        if r["split"] == split_name
        and (
            (subset_mode == "active" and r["active"] is True)
            or (subset_mode == "negative" and r["active"] is False)
            or (subset_mode == "full")
        )
    ]
    if task_ids is not None:
        rows = [r for r in rows if r["task_id"] in task_ids]
    if task_limit is not None:
        rows = rows[:task_limit]
    assert rows, f"No rows matched for split={split_name}, subset={subset_mode}"

    # Ensure git cache covers the exact repos/commits in `rows` (0 LLM calls)
    needed_by_repo: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        needed_by_repo[r["repo"]].add(r["base_sha"])

    git_cache_root.mkdir(parents=True, exist_ok=True)
    all_resolved = ensure_ten_repo_git_cache(
        data_root=data_root,
        git_cache_root=git_cache_root,
        splits=(split_name,),
    )
    repo_git_paths: dict[str, Path] = {
        repo: all_resolved[repo]
        for repo in sorted(needed_by_repo)
    }

    mod_hist, mod_enh = _load_issueexec_modules(issueexec_root)

    # Load `filter_test_cases_by_token_match` via IssueExec venv or direct import check
    output_dir.mkdir(parents=True)
    dk_dir = output_dir / "execution-root/domain-knowledge"
    inv_cache_dir = output_dir / "execution-root/base-test-inventories"
    dk_dir.mkdir(parents=True)
    inv_cache_dir.mkdir(parents=True)

    base_inv_cache: dict[tuple[str, str], Path] = {}
    targets_to_run: list[dict[str, Any]] = []
    locked_files: dict[str, str] = {}

    for row in rows:
        tid = row["task_id"]
        repo = row["repo"]
        pr_id = int(row["pr_id"])
        base_sha = row["base_sha"]
        base_snap = Path(row["base_snapshot_path"])
        assert base_snap.is_dir(), f"Missing base snapshot: {base_snap}"

        cache_rec = issue_cache[(repo, pr_id)]
        rendered = render_task_markdown(
            repository=repo,
            pr_id=pr_id,
            base_sha=base_sha,
            title=cache_rec["title"],
            body=cache_rec["body"],
            inline_issues=True,
            routed_spec=False,
            cache_record=cache_rec,
        )
        assert "## Automated Readiness Assessment" not in rendered["task_md"]
        problem_statement = rendered["approved_public_text"]

        host_diag_score = score_pr_text(
            title=cache_rec["title"],
            pr_body=cache_rec["body"],
            inlined_issues=list(cache_rec.get("inlined_issues") or []),
            skipped_pr_refs=list(cache_rec.get("skipped_pr_refs") or []),
            skipped_external_refs=list(cache_rec.get("skipped_external_refs") or []),
        )
        host_route = host_diag_score["stage1_route"]

        inv_key = (repo, base_sha)
        if inv_key not in base_inv_cache:
            inv_records = extract_static_testcase_inventory(base_snap)
            inv_path = inv_cache_dir / f"{repo.replace('/', '__')}__{base_sha[:12]}.json"
            write_json(inv_path, inv_records)
            base_inv_cache[inv_key] = inv_path
        else:
            inv_path = base_inv_cache[inv_key]
            inv_records = read_json(inv_path)

        # Deterministic BM25 candidate pre-filter via IssueExec's venv (`filter_test_cases_by_token_match`)
        t_dir = output_dir / "tasks" / tid
        plan_dir = t_dir / "planning-artifacts"
        inp_dir = t_dir / "experiment-inputs"
        out_attempt_dir = t_dir / "output"
        for d in (plan_dir, inp_dir, out_attempt_dir):
            d.mkdir(parents=True, exist_ok=True)

        task_md_path = inp_dir / "task.md"
        task_md_path.write_text(rendered["task_md"], encoding="utf-8")
        problem_path = inp_dir / "problem_statement.txt"
        problem_path.write_text(problem_statement, encoding="utf-8")

        bm25_out_path = t_dir / "bm25_candidates.json"
        cov_out_path = t_dir / "static_coverage_graph.json"
        task_dk_path = dk_dir / f"{tid}.json"

        shared_cache_key = hashlib.sha256(
            f"{tid}|{base_sha}|{sha256_file(inv_path)}|{sha256_file(problem_path)}".encode("utf-8")
        ).hexdigest()[:24]
        shared_task_cache = git_cache_root / "dk-prep-cache-v1" / f"{tid}__{shared_cache_key}"
        if (
            (shared_task_cache / "bm25_candidates.json").is_file()
            and (shared_task_cache / "static_coverage_graph.json").is_file()
            and (shared_task_cache / "dk.json").is_file()
        ):
            shutil.copy2(shared_task_cache / "bm25_candidates.json", bm25_out_path)
            shutil.copy2(shared_task_cache / "static_coverage_graph.json", cov_out_path)
            shutil.copy2(shared_task_cache / "dk.json", task_dk_path)
            bm25_candidates = read_json(bm25_out_path)
            dk_records = read_json(task_dk_path)
            print(f"[prepare cache HIT] {len(targets_to_run)+1}/{len(rows)} {tid} (bm25={len(bm25_candidates)}, dk={len(dk_records)})", flush=True)
        else:
            bm25_cmd = [
                str(DEFAULT_ISSUEEXEC_PYTHON),
                "-c",
                (
                    "import json, random, sys; "
                    f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r}); "
                    "from experiment.openspec_routed.issueexec_baseline import _install_issueexec_runtime_shims; "
                    "random.seed(42); "
                    f"from pathlib import Path as _P; _install_issueexec_runtime_shims(_P({str(issueexec_root)!r})); "
                    "from issueexec.localizer import filter_test_cases_by_token_match; "
                    "tests = json.loads(open(sys.argv[1], encoding='utf-8').read()); "
                    "desc = open(sys.argv[2], encoding='utf-8').read(); "
                    "filtered = filter_test_cases_by_token_match("
                    "issue_desc=desc, test_cases=tests, min_tests=10, max_tests=200, "
                    "random_backfill=True, strict_mode=False); "
                    "open(sys.argv[3], 'w', encoding='utf-8').write(json.dumps(filtered, ensure_ascii=False))"
                ),
                str(inv_path),
                str(problem_path),
                str(bm25_out_path),
            ]
            subprocess.run(bm25_cmd, check=True, capture_output=True, text=True, timeout=120)
            bm25_candidates = read_json(bm25_out_path)

            # Static AST 2-hop covered entities + strictly `<= base_sha` historical domain knowledge
            static_cov = build_static_ast_covered_entities(base_snap, bm25_candidates)
            write_json(cov_out_path, static_cov)

            dk_collector = BaseCommitScopedDomainKnowledgeCollector(
                git_repo_path=repo_git_paths[repo],
                base_sha=base_sha,
                mod_hist=mod_hist,
                mod_enh=mod_enh,
            )
            dk_records = dk_collector.collect_tokens_for_tests(
                [c["name"] for c in bm25_candidates],
                static_cov,
            )
            write_json(task_dk_path, dk_records)

            shared_task_cache.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bm25_out_path, shared_task_cache / "bm25_candidates.json")
            shutil.copy2(cov_out_path, shared_task_cache / "static_coverage_graph.json")
            shutil.copy2(task_dk_path, shared_task_cache / "dk.json")
            print(f"[prepare built] {len(targets_to_run)+1}/{len(rows)} {tid} (bm25={len(bm25_candidates)}, dk={len(dk_records)})", flush=True)

        for lf in (task_md_path, problem_path, bm25_out_path, task_dk_path):
            locked_files[str(lf.relative_to(output_dir))] = sha256_file(lf)

        targets_to_run.append({
            "order": len(targets_to_run) + 1,
            "task_id": tid,
            "repo": repo,
            "pr_id": pr_id,
            "base_sha": base_sha,
            "base_snapshot_path": str(base_snap),
            "baseline_method": "issueexec-stage1",
            "stage1_route": host_route,
            "task_dir": str(t_dir),
            "test_functions_path": str(inv_path),
            "total_repo_tests": len(inv_records),
            "bm25_candidate_count": len(bm25_candidates),
            "domain_knowledge_tests_with_tokens": len(dk_records),
            "task_md_sha256": sha256_file(task_md_path),
            "domain_knowledge_sha256": sha256_file(task_dk_path),
        })

    for p in inv_cache_dir.glob("*.json"):
        locked_files[str(p.relative_to(output_dir))] = sha256_file(p)

    eff_top_n = 5 if prompt_mode == "original_top5" else top_n
    version_tag = f"external-baseline-issueexec-stage1-full-zeroexec-{prompt_mode}"
    if spec.profile_name != DEFAULT_MODEL_PROFILE:
        version_tag = f"{version_tag}-{spec.profile_name}"

    plan = {
        "version": version_tag,
        "baseline_family": "issueexec_stage1",
        "baseline_method": "issueexec-stage1",
        "spec_version": "issueexec-stage1",
        "prompt_mode": prompt_mode,
        "top_n": eff_top_n,
        "issueexec_root": str(issueexec_root),
        "issueexec_python": str(DEFAULT_ISSUEEXEC_PYTHON),
        "domain_knowledge_mode": "full_zero_exec_static_ast_and_ancestors_le_base_sha",
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "model_provider": spec.provider_name,
        "provider_host": spec.provider_host,
        "model_reasoning_effort": spec.reasoning_effort,
        "created_at": now_utc(),
        "split": split_name,
        "subset_mode": subset_mode,
        "inline_pre_pr_issues": True,
        "routed_spec_card": False,
        "with_ti": False,
        "fv_enabled": False,
        "max_parallel": 5,
        "active_total": len(targets_to_run),
        "reused_sealed_count": 0,
        "pending_run_count": len(targets_to_run),
        "reused_targets": [],
        "targets": targets_to_run,
        "split_manifest_sha256": sha256_file(data_root / "split-manifest.json"),
    }
    write_json(output_dir / "plan.json", plan)
    write_json(output_dir / "execution-lock.json", {"plan_sha256": sha256_file(output_dir / "plan.json"), "files": locked_files})
    write_json(output_dir / "authorization.json", {
        "status": "PREPARATION_ONLY",
        "formal_execution_authorized": False,
        "baseline_method": "issueexec-stage1",
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "split": split_name,
        "target_limit": len(targets_to_run),
        "plan_sha256": sha256_file(output_dir / "plan.json"),
    })
    return plan


def run_issueexec_offline_probe(output_dir: Path) -> dict[str, Any]:
    """Run zero-LLM, zero-credential `mock=True` dry-run through real `IssueExec` `RelatedTestRetriever`."""
    plan = verify_lock(output_dir)
    issueexec_root = Path(plan["issueexec_root"])
    dk_dir = output_dir / "execution-root/domain-knowledge"
    if str(BENCH) not in sys.path:
        sys.path.insert(0, str(BENCH))
    from batch.public_detect import contract as pub_contract

    by_repo: dict[str, dict[str, Any]] = {}
    for t in plan["targets"]:
        if t["repo"] not in by_repo:
            by_repo[t["repo"]] = t

    results = []
    for repo, t in sorted(by_repo.items()):
        t_dir = Path(t["task_dir"])
        prob_path = t_dir / "experiment-inputs/problem_statement.txt"
        inv_path = Path(t["test_functions_path"])
        base_snap = Path(t["base_snapshot_path"])
        assert inv_path.is_file() and prob_path.is_file() and base_snap.is_dir()

        # Verify first discovered static test validates cleanly against `public_detect/contract.py`
        inv_list = read_json(inv_path)
        assert inv_list, f"Zero static tests discovered for {repo}"
        first_id = inv_list[0]["name"]
        p_rel, sym = first_id.split("::", 1)
        v_chk = pub_contract.validate(
            {"candidates": [{"path": p_rel, "symbols": [sym], "reason": "offline probe"}]},
            base_snap,
            "testcase-v1",
        )
        assert v_chk["structure_valid"] and v_chk["identity_valid"], f"Contract mismatch on {first_id}: {v_chk}"

        # Dry-run real `RelatedTestRetriever(..., mock=True)` inside IssueExec's `.venv` (0 network calls)
        probe_log = t_dir / "output/offline-probe.log"
        nlpu_root = Path(__file__).resolve().parents[2]
        cmd = [
            str(DEFAULT_ISSUEEXEC_PYTHON),
            "-c",
            (
                "import json, random, sys; "
                "from pathlib import Path; "
                f"sys.path.insert(0, {str(nlpu_root)!r}); "
                "from experiment.openspec_routed.issueexec_baseline import ("
                "_install_issueexec_runtime_shims, _patch_issueexec_offline_tokenizer); "
                f"_install_issueexec_runtime_shims(Path({str(issueexec_root)!r})); "
                "_patch_issueexec_offline_tokenizer(); "
                "random.seed(42); "
                "from issueexec.localizer import RelatedTestRetriever; "
                "from issueexec.utils.utils import setup_logger; "
                "tid, inv_p, prob_p, dk_p, log_p = sys.argv[1:6]; "
                "logger = setup_logger(log_p); "
                "prob = open(prob_p, encoding='utf-8').read(); "
                "r = RelatedTestRetriever("
                "  tid, {}, prob, 'gpt-4o-2024-05-13', 'openai', logger, "
                "  test_functions_path=inv_p, expand_query=False, "
                "  domain_knowledge_path=dk_p, use_online_domain_knowledge=False"
                "); "
                "found, meta, traj = r.localize(top_n=5, mock=True); "
                "print(json.dumps({'pass': True, 'filtered_candidates': len(r.test_functions), "
                "'dk_merged': sum(1 for x in r.test_functions if x.get('domain_tokens')), "
                "'mock_prompt_tokens_est': traj.get('usage', {}).get('prompt_tokens', 0)}))"
            ),
            t["task_id"],
            str(inv_path),
            str(prob_path),
            str(dk_dir),
            str(probe_log),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"IssueExec mock probe failed for {repo}: {proc.stderr}\n{proc.stdout}")
        out_line = [ln for ln in proc.stdout.strip().splitlines() if ln.strip().startswith("{")][-1]
        parsed = json.loads(out_line)
        assert parsed["pass"] is True and parsed["filtered_candidates"] > 0
        results.append({"repo": repo, "task_id": t["task_id"], **parsed})

    summary = {
        "status": "PASS",
        "checked_at": now_utc(),
        "baseline_method": "issueexec-stage1",
        "model_profile": plan["model_profile"],
        "model_slug": plan["model_slug"],
        "probed_repositories": len(results),
        "model_requests": 0,
        "credentials_mounted": False,
        "results": results,
    }
    write_json(output_dir / "offline-acceptance.json", summary)
    return summary


def authorize_issueexec_output(output_dir: Path, *, note: str = "Explicitly authorized by user") -> dict[str, Any]:
    plan = verify_lock(output_dir)
    spec = resolve_model_profile(plan["model_profile"])
    acceptance = read_json(output_dir / "offline-acceptance.json")
    assert acceptance.get("status") == "PASS", "offline-acceptance.json must PASS before authorization"
    secret_file = resolve_secret_file(spec)
    assert secret_file.is_file(), f"Missing secret file for {spec.profile_name}: {secret_file}"
    auth = read_json(output_dir / "authorization.json")
    assert auth["plan_sha256"] == sha256_file(output_dir / "plan.json")
    auth["status"] = "AUTHORIZED"
    auth["formal_execution_authorized"] = True
    auth["authorized_at"] = now_utc()
    auth["authorization_note"] = note
    write_json(output_dir / "authorization.json", auth)
    return auth


_WORKER_RUNNER_CODE = r"""
import json
import random
import sys
from pathlib import Path

nlpu_root, issueexec_root, cfg_json = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, nlpu_root)
sys.path.insert(0, issueexec_root)
random.seed(42)

from experiment.openspec_routed.issueexec_baseline import (
    UPDATE_NECESSITY_TESTS_PROMPT,
    _install_issueexec_runtime_shims,
    _patch_issueexec_offline_tokenizer,
    call_responses_api,
    sanitize_issueexec_parsed_lines,
)
from experiment.openspec_routed.model_profiles import resolve_model_profile
_install_issueexec_runtime_shims(Path(issueexec_root))
_patch_issueexec_offline_tokenizer()
import issueexec.localizer as ie_localizer
import issueexec.utils.model as ie_model
from issueexec.utils.utils import setup_logger

cfg = json.loads(cfg_json)
spec = resolve_model_profile(cfg["model_profile"])
api_key = Path(cfg["secret_file"]).read_text(encoding="utf-8").strip()
assert api_key, "Empty API key file"

call_records = []

class ResponsesAPIDecoder(ie_model.DecoderBase):
    def __init__(self, name: str, logger, **kwargs) -> None:
        super().__init__(name, logger, **kwargs)

    def codegen(self, message: str, num_samples: int = 1, prompt_cache: bool = False):
        res = call_responses_api(
            spec=spec,
            api_key=api_key,
            prompt_text=message,
            max_output_tokens=65536,
            timeout_seconds=600,
        )
        call_records.append(res)
        return [{
            "response": res["response_text"],
            "usage": {
                "prompt_tokens": res["usage"]["prompt_tokens"],
                "completion_tokens": res["usage"]["completion_tokens"],
            },
        }]

    def is_direct_completion(self) -> bool:
        return False

def _patched_make_model(model, backend, logger, batch_size=1, max_tokens=1024, temperature=0.0):
    return ResponsesAPIDecoder(
        name=spec.model_slug,
        logger=logger,
        batch_size=1,
        temperature=0.0,
        max_new_tokens=16384,
    )

ie_model.make_model = _patched_make_model

logger = setup_logger(cfg["log_file"])
prob = Path(cfg["problem_path"]).read_text(encoding="utf-8")
retriever = ie_localizer.RelatedTestRetriever(
    cfg["task_id"],
    {},
    prob,
    spec.model_slug,
    "openai",
    logger,
    test_functions_path=cfg["test_functions_path"],
    expand_query=False,
    domain_knowledge_path=cfg["domain_knowledge_dir"],
    use_online_domain_knowledge=False,
)
if cfg["prompt_mode"] == "update_necessity":
    retriever.obtain_relevant_tests_prompt = UPDATE_NECESSITY_TESTS_PROMPT

_orig_parse_lines = retriever._parse_model_return_lines
retriever._parse_model_return_lines = lambda raw_out: sanitize_issueexec_parsed_lines(
    raw_out,
    _orig_parse_lines(raw_out),
)

found_tests, metadata, traj = retriever.localize(top_n=int(cfg["top_n"]), mock=False)
# Filter empty lines gracefully when model outputs an empty ```\n``` code block
selected_names = [
    t["name"].strip()
    for t in found_tests
    if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"].strip()
]

usage_sum = {
    "prompt_tokens": sum(r["usage"]["prompt_tokens"] for r in call_records),
    "completion_tokens": sum(r["usage"]["completion_tokens"] for r in call_records),
    "total_tokens": sum(r["usage"]["total_tokens"] for r in call_records),
    "cached_input_tokens": sum(r["usage"]["cached_input_tokens"] for r in call_records),
    "reasoning_output_tokens": sum(r["usage"]["reasoning_output_tokens"] for r in call_records),
    "api_calls": len(call_records),
}

out_payload = {
    "ok": True,
    "task_id": cfg["task_id"],
    "selected_tests": sorted(set(selected_names)),
    "metadata": metadata,
    "usage": usage_sum,
    "responses_meta": [
        {"response_id": r.get("response_id"), "returned_model": r.get("returned_model"), "status": r.get("status"), "usage": r["usage"]}
        for r in call_records
    ],
}
Path(cfg["result_file"]).write_text(json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
"""


def run_authorized_issueexec_targets(
    output_dir: Path,
    *,
    authorize_live: bool = False,
    max_parallel: int = 5,
) -> dict[str, Any]:
    """Execute authorized `IssueExec (Stage-1)` targets across `max_parallel` workers and seal `testcase-v1` drafts."""
    if not authorize_live:
        raise RuntimeError("Live model execution refused: pass --authorize-live-models explicitly")
    auth = read_json(output_dir / "authorization.json")
    if auth.get("formal_execution_authorized") is not True:
        raise RuntimeError("authorization.json formal_execution_authorized is False; refusing live model calls")
    plan = verify_lock(output_dir)
    spec = resolve_model_profile(plan["model_profile"])
    secret_file = resolve_secret_file(spec)
    assert secret_file.is_file(), f"Missing secret file for {spec.profile_name}: {secret_file}"
    assert auth["plan_sha256"] == sha256_file(output_dir / "plan.json")
    acceptance = read_json(output_dir / "offline-acceptance.json")
    assert acceptance.get("status") == "PASS", "offline-acceptance.json must PASS before live runs"

    nlpu_root = Path(__file__).resolve().parents[2]
    issueexec_root = Path(plan["issueexec_root"])
    dk_dir = output_dir / "execution-root/domain-knowledge"

    if str(BENCH) not in sys.path:
        sys.path.insert(0, str(BENCH))
    from batch.public_detect import contract as pub_contract

    db_path = output_dir / "ledger.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS runs (task_id TEXT PRIMARY KEY, state TEXT NOT NULL, detail TEXT NOT NULL)")
        completed = {
            tid for (tid, st) in db.execute("SELECT task_id, state FROM runs")
            if st == "DETECT_SEALED"
        }

    pending = [t for t in plan["targets"] if t["task_id"] not in completed]
    total_targets = len(plan["targets"])
    db_lock = threading.Lock()
    abort_event = threading.Event()

    write_json(output_dir / "execution-status.json", {
        "stage": "RUNNING",
        "baseline_method": "issueexec-stage1",
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "started_at": now_utc(),
        "completed": len(completed),
        "total_targets": total_targets,
        "max_parallel": max_parallel,
    })

    def execute_one(t: dict[str, Any]) -> tuple[str, str]:
        if abort_event.is_set():
            return t["task_id"], "ABORTED_API_REFUSAL"
        tid = t["task_id"]
        t_dir = Path(t["task_dir"])
        out_dir = t_dir / "output"
        plan_dir = t_dir / "planning-artifacts"
        result_file = out_dir / "issueexec-stage1-result.json"
        log_file = out_dir / "issueexec-stage1.log"
        result_file.unlink(missing_ok=True)
        log_file.unlink(missing_ok=True)

        with db_lock, sqlite3.connect(db_path) as db:
            db.execute(
                "INSERT OR REPLACE INTO runs VALUES (?, ?, ?)",
                (tid, "RUNNING", json.dumps({"started_at": now_utc()})),
            )

        worker_cfg = {
            "task_id": tid,
            "model_profile": spec.profile_name,
            "secret_file": str(secret_file),
            "problem_path": str(t_dir / "experiment-inputs/problem_statement.txt"),
            "test_functions_path": t["test_functions_path"],
            "domain_knowledge_dir": str(dk_dir),
            "prompt_mode": plan["prompt_mode"],
            "top_n": plan["top_n"],
            "log_file": str(log_file),
            "result_file": str(result_file),
        }
        try:
            proc = subprocess.run(
                [
                    str(DEFAULT_ISSUEEXEC_PYTHON),
                    "-c",
                    _WORKER_RUNNER_CODE,
                    str(nlpu_root),
                    str(issueexec_root),
                    json.dumps(worker_cfg),
                ],
                capture_output=True,
                text=True,
                timeout=1200,
            )
            proc_rc = proc.returncode
            proc_stdout = proc.stdout or ""
            proc_stderr = proc.stderr or ""
        except subprocess.TimeoutExpired as exc:
            proc_rc = 124
            proc_stdout = (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
            proc_stderr = (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")) + "\nSUBPROCESS_TIMEOUT_1200S\n"
        (out_dir / "worker.stderr.log").write_text(proc_stderr, encoding="utf-8")

        draft_path = plan_dir / "detection-draft.json"
        published_ok = False
        err_msg: str | None = None

        if _api_refusal(proc_stderr + "\n" + proc_stdout, spec.profile_name):
            abort_event.set()
            state = "REFUSED_API_BALANCE_OR_KEY"
            err_msg = proc_stderr[-500:]
        elif proc_rc == 0 and result_file.is_file():
            payload = read_json(result_file)
            selected_ids = payload.get("selected_tests") or []
            draft_doc = testcases_to_detection_draft(selected_ids, reason="issueexec stage1 prediction")
            v_chk = pub_contract.validate(draft_doc, Path(t["base_snapshot_path"]), "testcase-v1")
            if v_chk["structure_valid"] and v_chk["identity_valid"]:
                write_json(draft_path, draft_doc)
                usage = payload["usage"]
                write_json(out_dir / "token-usage.json", {
                    "schema": "token-usage-v1",
                    "status": "RECORDED",
                    "input_tokens": usage["prompt_tokens"],
                    "cached_input_tokens": usage["cached_input_tokens"],
                    "output_tokens": usage["completion_tokens"],
                    "reasoning_output_tokens": usage["reasoning_output_tokens"],
                    "total_tokens": usage["total_tokens"],
                    "api_calls": usage["api_calls"],
                })
                published_ok = True
                state = "DETECT_SEALED"
            else:
                state = "FAILED"
                err_msg = f"CONTRACT_INVALID: {v_chk['errors'][:3]}"
        else:
            state = "FAILED"
            err_msg = (proc_stderr or proc_stdout)[-500:]

        detail = {
            "finished_at": now_utc(),
            "baseline_method": "issueexec-stage1",
            "model_profile": spec.profile_name,
            "model_slug": spec.model_slug,
            "returncode": proc_rc,
            "published_ok": published_ok,
            "error": err_msg,
            "draft_sha256": sha256_file(draft_path) if draft_path.is_file() else None,
        }
        write_json(t_dir / "seal.json", {"state": state, "task_id": tid, **detail})
        with db_lock, sqlite3.connect(db_path) as db:
            db.execute("INSERT OR REPLACE INTO runs VALUES (?, ?, ?)", (tid, state, json.dumps(detail)))
            live_counts = Counter(st for (_, st) in db.execute("SELECT task_id, state FROM runs") if st != "RUNNING")
            write_json(output_dir / "execution-status.json", {
                "stage": "ABORTED_API_REFUSAL" if abort_event.is_set() else "RUNNING",
                "baseline_method": "issueexec-stage1",
                "model_profile": spec.profile_name,
                "model_slug": spec.model_slug,
                "updated_at": now_utc(),
                "completed": sum(live_counts.values()),
                "total_targets": total_targets,
                "counts": dict(live_counts),
                "last_finished_task": tid,
                "last_state": state,
            })
        print(f"[{state}] issueexec-stage1 | {tid} (rc={proc_rc})", flush=True)
        return tid, state

    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        futs = [pool.submit(execute_one, t) for t in pending]
        for f in as_completed(futs):
            f.result()

    with sqlite3.connect(db_path) as db:
        counts = Counter(st for (_, st) in db.execute("SELECT task_id, state FROM runs"))
    summary = {
        "status": "COMPLETE",
        "at": now_utc(),
        "baseline_method": "issueexec-stage1",
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "counts": dict(counts),
    }
    write_json(output_dir / "completion.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_git = sub.add_parser("ensure-git-cache")
    p_git.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_git.add_argument("--git-cache-root", type=Path, default=DEFAULT_GIT_CACHE_ROOT)

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_prep.add_argument("--split", required=True, choices=("dev", "id_test", "ood_test"))
    p_prep.add_argument("--subset-mode", default="active", choices=("active", "negative", "full"))
    p_prep.add_argument("--model-profile", default=DEFAULT_MODEL_PROFILE, choices=CLI_MODEL_PROFILE_CHOICES)
    p_prep.add_argument("--prompt-mode", default="update_necessity", choices=("update_necessity", "original_top5"))
    p_prep.add_argument("--top-n", type=int, default=20)
    p_prep.add_argument("--issueexec-root", type=Path, default=DEFAULT_ISSUEEXEC_ROOT)
    p_prep.add_argument("--git-cache-root", type=Path, default=DEFAULT_GIT_CACHE_ROOT)
    p_prep.add_argument("--task-ids", default="")
    p_prep.add_argument("--task-limit", type=int, default=None)
    p_prep.add_argument("--output", type=Path, required=True)

    p_probe = sub.add_parser("probe")
    p_probe.add_argument("--output", type=Path, required=True)

    p_auth = sub.add_parser("authorize")
    p_auth.add_argument("--output", type=Path, required=True)
    p_auth.add_argument("--note", default="Explicitly authorized by user")

    p_run = sub.add_parser("run")
    p_run.add_argument("--output", type=Path, required=True)
    p_run.add_argument("--authorize-live-models", action="store_true")
    p_run.add_argument("--max-parallel", type=int, default=5)

    p_eval = sub.add_parser("evaluate-aggregate")
    p_eval.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_eval.add_argument("--output", type=Path, required=True)

    p_b93 = sub.add_parser("eval-blind93")
    p_b93.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_b93.add_argument("--id-output", type=Path, required=True)
    p_b93.add_argument("--ood-output", type=Path, required=True)
    p_b93.add_argument("--report-out", type=Path, required=True)
    p_b93.add_argument("--v42-blind-root", type=Path, default=None)

    args = parser.parse_args()
    if args.action == "ensure-git-cache":
        resolved = ensure_ten_repo_git_cache(data_root=args.data_root, git_cache_root=args.git_cache_root)
        print(json.dumps({k: str(v) for k, v in sorted(resolved.items())}, indent=2))
        return 0
    if args.action == "prepare":
        t_ids = {x.strip() for x in args.task_ids.split(",") if x.strip()} if args.task_ids.strip() else None
        plan = prepare_issueexec_split_run(
            data_root=args.data_root,
            split_name=args.split,
            output_dir=args.output,
            subset_mode=args.subset_mode,
            model_profile=args.model_profile,
            prompt_mode=args.prompt_mode,
            top_n=args.top_n,
            issueexec_root=args.issueexec_root,
            git_cache_root=args.git_cache_root,
            task_ids=t_ids,
            task_limit=args.task_limit,
        )
        print(json.dumps({
            "status": "PREPARED",
            "version": plan["version"],
            "model_profile": plan["model_profile"],
            "pending_runs": plan["pending_run_count"],
        }))
        return 0
    if args.action == "probe":
        res = run_issueexec_offline_probe(args.output)
        print(json.dumps({"status": res["status"], "probed_repositories": res["probed_repositories"]}))
        return 0
    if args.action == "authorize":
        res = authorize_issueexec_output(args.output, note=args.note)
        print(json.dumps({"status": res["status"], "target_limit": res["target_limit"], "plan_sha256": res["plan_sha256"]}))
        return 0
    if args.action == "run":
        res = run_authorized_issueexec_targets(
            args.output,
            authorize_live=args.authorize_live_models,
            max_parallel=args.max_parallel,
        )
        print(json.dumps(res))
        return 0
    if args.action == "evaluate-aggregate":
        res = evaluate_aggregate(data_root=args.data_root, output_dir=args.output)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.action == "eval-blind93":
        res = evaluate_blind93_pair(
            data_root=args.data_root,
            id_output_dir=args.id_output,
            ood_output_dir=args.ood_output,
            report_out=args.report_out,
            v42_blind_root=args.v42_blind_root,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
