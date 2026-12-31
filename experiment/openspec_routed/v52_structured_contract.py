"""v5.2 Phase 2 (T13a & T13b): Independent structured Stage-2 evidence contract & material builder.

Preserves 100% reproducibility of `five-arm-q0-v1` in `v51_paired_stage2.py` by isolating:
1. `T13b` Symmetric Null-Hypothesis & Net-New-Feature Protection Prompt:
   - Eliminates implicit priming ("being woken implies P0 missed something").
   - Explicitly instructs returning `{"add": [], "remove": []}` when a PR introduces a net-new
     feature/option/compatible default whose tests would be newly authored rather than edited in-place,
     or when `/workspace` evidence is ambiguous/insufficient.
2. `T13a` Per-Method Structured Necessity Evidence & Counterevidence Schema (`v52-selective-structured-v1`):
   - Requires every `add` item to carry `test_id`, `reason_type`, `source_ref`, and `evidence`.
   - Explicitly supports four developer test-modification motives, including in-place extensions:
     * `direct_behavior_or_contract_conflict`
     * `signature_mock_or_call_migration`
     * `in_place_case_or_param_extension`
     * `test_or_env_maintenance`
   - Requires every `remove` item to carry concrete `/workspace` counterevidence (`counterevidence_type`,
     `source_ref`, `counterevidence`); unsubstantiated `remove` entries are quarantined so `P0` is never
     deleted without proof.
3. Coupled Host-Side `T12c` Static AST Necessity Guardrail:
   - Logs BOTH `p1_structured_only` (pure generation-side structured contract) and `p1` (structured
     contract + `T12c` method-level static AST necessity verification on batch expansions `>= 3`).
"""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

from .model_profiles import resolve_model_profile
from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v51_paired_stage2 import (
    ALLOWED_TRAIN_DATASETS,
    REMINDER_TOKENS_S2,
    ROLLOUT_LIMIT_TOKENS_S2,
    TIMEOUT_SECONDS_S2,
    _FORBIDDEN_GATE_HOST_COLUMNS,
    _get_git_head_sha,
)
from .v52_selective_policy import CalibratedC2PlusT12aGate, select_evidence_arm

BATCH_DIR = BENCH / "batch"
PUBLIC_V5_SRC = BATCH_DIR / "public_v5"
for _p in (str(BATCH_DIR), str(BENCH), str(PUBLIC_V5_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import identity_resolver as id_res  # type: ignore
from public_static_evidence import (  # type: ignore
    ADDITION_VERIFIER_VERSION,
    ANALYZER_VERSION,
    audit_visible_spans_from_utf8_bytes,
    build_or_load_source_index,
    extract_d_layer_structural_features,
    extract_task_clues,
    extract_task_evidence,
    verify_candidate_additions,
)

V52_CONTRACT_VERSION = "v52-selective-structured-v1"
V52_EVIDENCE_MODE = "v52-routed-q0-structured-v1"
V52_PLAN_SCHEMA = "v52-stage2-single-arm-plan-v1"
V52_SINGLE_ARM = "V52"
ALLOWED_ROUTED_EVIDENCE_ARMS: frozenset[str] = frozenset({
    "S",
    "S+Repo",
    "S+Repo+CS",
    "S+ConflictE4",
    "S+ExtHost",
})

ALLOWED_ADD_REASON_TYPES: tuple[str, ...] = (
    "direct_behavior_or_contract_conflict",
    "signature_mock_or_call_migration",
    "in_place_case_or_param_extension",
    "test_or_env_maintenance",
)

ALLOWED_REMOVE_COUNTEREVIDENCE_TYPES: tuple[str, ...] = (
    "input_or_default_not_triggered",
    "scope_or_target_mismatch",
    "covered_by_shared_fixture_or_import",
    "already_handles_behavior",
)

_PLACEHOLDER_REFS: frozenset[str] = frozenset({
    "",
    "-",
    "n/a",
    "na",
    "none",
    "null",
    "unknown",
    "tbd",
    "todo",
    "unspecified",
})

_VALID_SOURCE_REF_RE = re.compile(r"(?:\.py\b|(?::|#|\bline\s*|\bL)\d+)", re.IGNORECASE)
_INVALID_JSON_BACKSLASH_RE = re.compile(r'\\(?!(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))')

GENERIC_META_SUITE_STEMS: frozenset[str] = frozenset({
    "common",
    "sanity",
    "show_versions",
    "typing",
    "packaging",
    "conftest",
    "all_estimators",
    "docstring_parameters",
    "public_api",
})


def is_generic_meta_test_file(rel_path: str, task_markdown_lower: str = "") -> bool:
    """Return True if `rel_path` is a repository-wide generic meta/benchmark runner not explicitly named in task.md."""
    rp_low = str(rel_path or "").strip("/").lower()
    if not rp_low:
        return False
    if rp_low in task_markdown_lower or Path(rp_low).name in task_markdown_lower:
        return False
    if "/benchmarks/" in f"/{rp_low}/" or rp_low.startswith("benchmarks/"):
        return True
    raw_stem = Path(rp_low).stem
    norm_stem = re.sub(r"^test_|_test$", "", raw_stem)
    return norm_stem in GENERIC_META_SUITE_STEMS


def _v52_prompt_prefix_and_suffix(
    *,
    task_markdown: str,
    canonical_p0: list[str],
    include_prep_fixture_scope_hint: bool = False,
    allow_remove: bool = True,
    default_delta_contract_block: str = "",
) -> tuple[str, str]:
    p0_block = "\n".join(f"- `{cid}`" for cid in canonical_p0) if canonical_p0 else "- *(empty list `[]`)*"
    contract_sec = (
        f"\n{default_delta_contract_block.strip()}\n"
        if default_delta_contract_block and default_delta_contract_block.strip()
        else ""
    )
    prefix = (
        "# Stage-2 Test Update Verification Review\n\n"
        "You are reviewing an initial method-level test localization draft (`P0`) for a software engineering task.\n"
        "The repository at `/workspace` is the pre-task base snapshot (read-only). Do NOT run tests.\n\n"
        "## Public Task Description\n\n"
        f"{task_markdown.strip()}\n"
        f"{contract_sec}\n"
        "## Initial Sealed Draft (`P0`)\n\n"
        f"{p0_block}\n"
    )
    prep_hint = (
        "When a candidate relation has category `05_PREP_FIXTURE_SCOPE` (`fixture_definition`, `class_setup`, or "
        "`mock_target`), inspect its cited `refs` path and line span directly if method-local lines are insufficient "
        "to confirm input origin or mock isolation. "
        if include_prep_fixture_scope_hint
        else ""
    )
    if allow_remove:
        rule5_text = (
            "5. **Counterevidence-Only Removal (`remove`)**: Remove a method from `P0` ONLY when concrete `/workspace` "
            "counterevidence proves it does NOT need editing (`input_or_default_not_triggered`, `scope_or_target_mismatch`, "
            "`covered_by_shared_fixture_or_import`, or `already_handles_behavior`).\n"
        )
        rem_schema_block = (
            '  "remove": [\n'
            "    {\n"
            '      "test_id": "relative/test_file.py::test_existing_in_p0",\n'
            '      "counterevidence_type": "scope_or_target_mismatch",\n'
            '      "source_ref": "relative/test_file.py:L45-L52",\n'
            '      "counterevidence": "Exercises async client only; task modifies sync client."\n'
            "    }\n"
            "  ],\n"
        )
    elif not canonical_p0:
        rule5_text = (
            "5. **Empty Initial Draft (`P0 == []`)**: There are no `P0` methods to remove; always output "
            "`\"remove\": []` and focus strictly on verifying whether any candidate test requires editing under Rule 3.\n"
        )
        rem_schema_block = '  "remove": [],\n'
    else:
        rule5_text = (
            "5. **Draft Deletion Lock (`allow_remove = false`)**: Every method in `P0` has pre-verified direct target "
            "binding without omitted-default pass-through risk. Do NOT delete any `P0` item; always output `\"remove\": []` "
            "and focus strictly on verifying whether any omitted test needs to be added.\n"
        )
        rem_schema_block = '  "remove": [],\n'

    suffix = (
        "\n## Review Protocol, Symmetric Null-Hypothesis Guard & Structured Output Contract\n\n"
        "1. **Symmetric Null Hypothesis (No Implicit Wake-Up Bias)**: Being selected for this review does NOT imply "
        "`P0` missed tests or contains errors; any static candidate items above were retrieved mechanically from "
        "pre-task repository symbols. When `/workspace` evidence is insufficient or ambiguous, preserve `P0` unchanged.\n"
        "2. **Net-New Feature & Compatible-Default Protection**: If the task introduces a net-new capability, function, "
        "class, CLI flag, config option, or optional parameter whose default preserves existing call behavior—and "
        "existing tests only verify unchanged legacy behavior (so developers would add *new* test functions rather "
        "than edit existing ones)—do NOT add existing tests; return `\"add\": []` and `\"remove\": []`.\n"
        "3. **Per-Method Addition Necessity (`add`)**: Add an omitted existing test from `/workspace` ONLY if you verify "
        "at the individual method level that it requires editing under one of these four concrete motives (`reason_type`):\n"
        "   - `direct_behavior_or_contract_conflict`: Existing assertion, return value, exception, or warning check in this method directly changes or breaks.\n"
        "   - `signature_mock_or_call_migration`: Function/method signature, required/default argument binding, import path, or `mock.patch`/`monkeypatch` target used by this method must be updated.\n"
        "   - `in_place_case_or_param_extension`: Existing `@pytest.mark.parametrize` / case table or dedicated canonical test method for this exact target behavior has a direct coverage gap where the new case belongs in-place.\n"
        "   - `test_or_env_maintenance`: Task explicitly refactors, re-types, deduplicates, or updates fixtures/decorators/environment compatibility of this existing test method.\n"
        "4. **Anti-Sibling-Flood Guardrail**: Never bulk-add sibling test methods from the same test file/class merely "
        "because they touch the same module, helper, or fixture. Add multiple methods from one file ONLY when each "
        "method individually satisfies Rule 3 with its own `source_ref` (`relative/path.py:Lstart-Lend`).\n"
        f"{rule5_text}"
        "6. **Focused Verification & Strict Output Format**: Use targeted searches and bounded line reads around `P0` "
        f"and the listed candidate locations so you leave ample budget for your final response. {prep_hint}Keep `evidence` and "
        "`counterevidence` concise plain text (avoid raw unescaped backslashes). Output ONLY a single JSON object as "
        "your final message with this exact schema:\n"
        "```json\n"
        "{\n"
        '  "add": [\n'
        "    {\n"
        '      "test_id": "relative/test_file.py::TestClass.test_method",\n'
        '      "reason_type": "direct_behavior_or_contract_conflict",\n'
        '      "source_ref": "relative/test_file.py:L120-L134",\n'
        '      "evidence": "Calls target foo(-1) and asserts legacy return value -1."\n'
        "    }\n"
        "  ],\n"
        f"{rem_schema_block}"
        '  "notes": "Brief summary (use empty add and remove lists when P0 already holds)."\n'
        "}\n"
        "```\n"
    )
    return prefix, suffix


def render_v52_selective_prompt_with_offsets(
    *,
    routed_evidence_arm: str,
    task_markdown: str,
    canonical_p0: list[str],
    evidence_block: str,
    section_offsets: dict[str, tuple[int, int]] | None = None,
    include_prep_fixture_scope_hint: bool = False,
    allow_remove: bool = True,
    default_delta_contract_block: str = "",
) -> tuple[str, dict[str, Any]]:
    """Render single-arm `v5.2` Stage-2 prompt mounting frozen `Q0` `evidence_block` with exact UTF-8 byte offsets."""
    if routed_evidence_arm not in ALLOWED_ROUTED_EVIDENCE_ARMS:
        raise ValueError(
            f"Unsupported routed_evidence_arm: {routed_evidence_arm!r} (expected {sorted(ALLOWED_ROUTED_EVIDENCE_ARMS)})"
        )
    if not evidence_block or not evidence_block.strip():
        raise ValueError(f"Empty evidence_block for routed_evidence_arm={routed_evidence_arm!r}")

    prefix, suffix = _v52_prompt_prefix_and_suffix(
        task_markdown=task_markdown,
        canonical_p0=canonical_p0,
        include_prep_fixture_scope_hint=include_prep_fixture_scope_hint,
        allow_remove=allow_remove,
        default_delta_contract_block=default_delta_contract_block,
    )
    prefix_end = len(prefix.encode("utf-8"))
    sec = section_offsets or {}

    ev_with_sep = f"\n{evidence_block}"
    ev_bytes = ev_with_sep.encode("utf-8")
    ev_start = prefix_end
    ev_end = ev_start + len(ev_bytes)

    def _shift(key: str) -> tuple[int, int] | None:
        sp = sec.get(key)
        if not sp or sp == (0, 0) or sp == [0, 0] or int(sp[0]) < 0:
            return None
        return (ev_start + 1 + int(sp[0]), ev_start + 1 + int(sp[1]))

    prompt_txt = f"{prefix}{ev_with_sep}{suffix}"
    total_bytes = len(prompt_txt.encode("utf-8"))
    return prompt_txt, {
        "contract_version": V52_CONTRACT_VERSION,
        "routed_evidence_arm": routed_evidence_arm,
        "prefix_end_byte": prefix_end,
        "evidence_start_byte": ev_start,
        "evidence_end_byte": ev_end,
        "base_json_span": _shift("base_json"),
        "repo_facts_span": _shift("repo_facts"),
        "cs_questions_span": _shift("cs_questions"),
        "suffix_start_byte": ev_end,
        "total_bytes": total_bytes,
        "full_prompt_sha256": hashlib.sha256(prompt_txt.encode("utf-8")).hexdigest(),
    }


def _normalize_add_reason_type(raw_val: Any) -> str | None:
    tok = re.sub(r"[\s\-]+", "_", str(raw_val or "").strip().lower()).strip("_")
    if not tok:
        return None
    if tok in ALLOWED_ADD_REASON_TYPES:
        return tok
    if any(k in tok for k in ("in_place", "parametrize", "param_table", "case_table", "coverage_gap", "param_extension", "case_extension", "table_extension")):
        return "in_place_case_or_param_extension"
    if any(k in tok for k in ("signature", "mock", "monkeypatch", "patch", "call_migration", "import", "kwarg_migration", "api_migration")):
        return "signature_mock_or_call_migration"
    if any(k in tok for k in ("maintenance", "fixture", "env", "refactor", "typing", "type_annot", "decorator")):
        return "test_or_env_maintenance"
    if any(k in tok for k in ("conflict", "behavior", "contract", "assertion", "exception", "warning", "return_value")):
        return "direct_behavior_or_contract_conflict"
    return None


def _normalize_remove_counterevidence_type(raw_val: Any) -> str | None:
    tok = re.sub(r"[\s\-]+", "_", str(raw_val or "").strip().lower()).strip("_")
    if not tok:
        return None
    if tok in ALLOWED_REMOVE_COUNTEREVIDENCE_TYPES:
        return tok
    if any(k in tok for k in ("default", "not_triggered", "untriggered", "input_not", "normalized")):
        return "input_or_default_not_triggered"
    if any(k in tok for k in ("shared", "fixture", "helper", "import_level", "module_level")):
        return "covered_by_shared_fixture_or_import"
    if any(k in tok for k in ("already", "handles", "compatible", "passing_as_is")):
        return "already_handles_behavior"
    if any(k in tok for k in ("scope", "mismatch", "unrelated", "different_target", "wrong_target")):
        return "scope_or_target_mismatch"
    return None


def _is_valid_source_ref(ref_val: Any) -> bool:
    s = str(ref_val or "").strip()
    if s.lower() in _PLACEHOLDER_REFS or len(s) < 4:
        return False
    return bool(_VALID_SOURCE_REF_RE.search(s))


def _extract_json_candidates(txt: str) -> list[str]:
    candidates: list[str] = []
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", txt, flags=re.DOTALL)
    if fenced:
        candidates.extend(reversed(fenced))
    if txt.startswith("{") and txt.endswith("}"):
        candidates.append(txt)
    # Balanced brace scan from end for the last JSON object containing `"add"` or `"remove"`
    depth = 0
    in_str = False
    esc = False
    end_idx = -1
    spans: list[str] = []
    for i in range(len(txt) - 1, -1, -1):
        ch = txt[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            # Check if quote is escaped by counting preceding backslashes
            bs = 0
            j = i - 1
            while j >= 0 and txt[j] == "\\":
                bs += 1
                j -= 1
            if bs % 2 == 0:
                in_str = True
            continue
        if ch == "}":
            if depth == 0:
                end_idx = i
            depth += 1
        elif ch == "{":
            if depth > 0:
                depth -= 1
                if depth == 0 and end_idx > i:
                    spans.append(txt[i : end_idx + 1])
    candidates.extend(spans[:4])
    start = txt.find("{")
    end = txt.rfind("}")
    if start >= 0 and end > start:
        candidates.append(txt[start : end + 1])
    # Deduplicate preserving order
    out: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def _repair_invalid_json_backslashes_in_strings(raw_json: str) -> str:
    """Deterministically double invalid JSON backslashes inside double-quoted JSON string literals ONLY."""
    out: list[str] = []
    in_str = False
    i = 0
    n = len(raw_json)
    while i < n:
        ch = raw_json[i]
        if not in_str:
            out.append(ch)
            if ch == '"':
                in_str = True
            i += 1
            continue
        if ch == '"':
            in_str = False
            out.append(ch)
            i += 1
            continue
        if ch == "\\":
            nxt = raw_json[i + 1 : i + 6]
            if nxt and (
                nxt[0] in '"\\/bfnrt'
                or (nxt[0] == "u" and len(nxt) >= 5 and all(c in "0123456789abcdefABCDEF" for c in nxt[1:5]))
            ):
                out.append("\\")
                out.append(nxt[0])
                i += 2
                continue
            out.append("\\\\")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _repair_trailing_json_commas_outside_strings(raw_json: str) -> str:
    """Deterministically strip trailing commas immediately before `]` or `}` outside JSON strings."""
    out: list[str] = []
    in_str = False
    esc = False
    n = len(raw_json)
    for i, ch in enumerate(raw_json):
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            continue
        if ch == ",":
            j = i + 1
            while j < n and raw_json[j] in " \t\r\n":
                j += 1
            if j < n and raw_json[j] in "]}":
                continue
        out.append(ch)
    return "".join(out)


def parse_v52_structured_delta(
    raw_text: str,
    *,
    min_evidence_chars: int = 8,
) -> tuple[dict[str, Any] | None, str | None]:
    """Independently parse & validate `v52-selective-structured-v1` Stage-2 JSON output.

    - Top-level malformed JSON / non-object / non-list `add` or `remove` returns `(None, error_code)`
      so the caller deterministically falls back `P1 = P0`.
    - Individual items inside `add` or `remove` that lack required structured fields (`reason_type` /
      `counterevidence_type`, valid `source_ref`, or concrete `evidence` / `counterevidence`) are
      quarantined into `unsubstantiated_add` / `unsubstantiated_remove` rather than silently accepted.
    """
    txt = (raw_text or "").strip()
    if not txt:
        return None, "empty_response"

    doc: Any = None
    last_exc: Exception | None = None
    repaired_backslash = False
    repaired_trailing_comma = False

    for cand in _extract_json_candidates(txt):
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict) and ("add" in parsed or "remove" in parsed):
                doc = parsed
                repaired_backslash = False
                repaired_trailing_comma = False
                break
            if doc is None:
                doc = parsed
        except ValueError as exc:
            last_exc = exc
            rep = cand
            used_bs = False
            used_tc = False
            if "escape" in str(exc).lower():
                rep = _repair_invalid_json_backslashes_in_strings(rep)
                used_bs = rep != cand
            rep_tc = _repair_trailing_json_commas_outside_strings(rep)
            if rep_tc != rep:
                rep = rep_tc
                used_tc = True
            if used_bs or used_tc:
                try:
                    parsed = json.loads(rep)
                    if isinstance(parsed, dict) and ("add" in parsed or "remove" in parsed):
                        doc = parsed
                        repaired_backslash = used_bs
                        repaired_trailing_comma = used_tc
                        break
                    if doc is None:
                        doc = parsed
                        repaired_backslash = used_bs
                        repaired_trailing_comma = used_tc
                except ValueError as exc2:
                    last_exc = exc2

    if doc is None:
        return None, f"json_parse_error:{last_exc}"
    if not isinstance(doc, dict):
        return None, "not_json_object"

    add_raw = doc.get("add", [])
    rem_raw = doc.get("remove", [])
    if not isinstance(add_raw, list) or not isinstance(rem_raw, list):
        return None, "add_or_remove_not_list"

    structured_add: list[dict[str, str]] = []
    unsubstantiated_add: list[dict[str, Any]] = []
    for idx, entry in enumerate(add_raw):
        if not isinstance(entry, dict):
            unsubstantiated_add.append({
                "index": idx,
                "raw": entry,
                "reject_reason": "add_item_not_object",
            })
            continue
        tid = str(entry.get("test_id") or "").strip()
        raw_rt = entry.get("reason_type")
        norm_rt = _normalize_add_reason_type(raw_rt)
        sref = str(entry.get("source_ref") or entry.get("edit_location") or entry.get("source_location") or "").strip()
        ev = str(entry.get("evidence") or entry.get("source_evidence") or "").strip()

        if not tid:
            unsubstantiated_add.append({"index": idx, "raw": entry, "reject_reason": "missing_test_id"})
            continue
        if norm_rt is None:
            unsubstantiated_add.append({"index": idx, "test_id": tid, "raw_reason_type": raw_rt, "reject_reason": "invalid_or_missing_reason_type"})
            continue
        if not _is_valid_source_ref(sref):
            unsubstantiated_add.append({"index": idx, "test_id": tid, "source_ref": sref, "reject_reason": "invalid_or_missing_source_ref"})
            continue
        if len(re.sub(r"\s+", "", ev)) < min_evidence_chars:
            unsubstantiated_add.append({"index": idx, "test_id": tid, "reject_reason": "insufficient_evidence_text"})
            continue

        structured_add.append({
            "test_id": tid,
            "reason_type": norm_rt,
            "reason_type_raw": str(raw_rt or "").strip(),
            "source_ref": sref[:200],
            "evidence": ev[:500],
        })

    structured_remove: list[dict[str, str]] = []
    unsubstantiated_remove: list[dict[str, Any]] = []
    for idx, entry in enumerate(rem_raw):
        if not isinstance(entry, dict):
            unsubstantiated_remove.append({
                "index": idx,
                "raw": entry,
                "reject_reason": "remove_item_not_object",
            })
            continue
        tid = str(entry.get("test_id") or "").strip()
        raw_ct = entry.get("counterevidence_type") or entry.get("reason_type")
        norm_ct = _normalize_remove_counterevidence_type(raw_ct)
        sref = str(entry.get("source_ref") or entry.get("source_location") or "").strip()
        cev = str(entry.get("counterevidence") or entry.get("evidence") or "").strip()

        if not tid:
            unsubstantiated_remove.append({"index": idx, "raw": entry, "reject_reason": "missing_test_id"})
            continue
        if norm_ct is None:
            unsubstantiated_remove.append({"index": idx, "test_id": tid, "raw_counterevidence_type": raw_ct, "reject_reason": "invalid_or_missing_counterevidence_type"})
            continue
        if not _is_valid_source_ref(sref):
            unsubstantiated_remove.append({"index": idx, "test_id": tid, "source_ref": sref, "reject_reason": "invalid_or_missing_source_ref"})
            continue
        if len(re.sub(r"\s+", "", cev)) < min_evidence_chars:
            unsubstantiated_remove.append({"index": idx, "test_id": tid, "reject_reason": "insufficient_counterevidence_text"})
            continue

        structured_remove.append({
            "test_id": tid,
            "counterevidence_type": norm_ct,
            "counterevidence_type_raw": str(raw_ct or "").strip(),
            "source_ref": sref[:200],
            "counterevidence": cev[:500],
        })

    return {
        "contract_version": V52_CONTRACT_VERSION,
        "add": [r["test_id"] for r in structured_add],
        "remove": [r["test_id"] for r in structured_remove],
        "structured_add": structured_add,
        "structured_remove": structured_remove,
        "unsubstantiated_add": unsubstantiated_add,
        "unsubstantiated_remove": unsubstantiated_remove,
        "json_backslash_repaired": repaired_backslash,
        "json_trailing_comma_repaired": repaired_trailing_comma,
        "notes": str(doc.get("notes") or "")[:600],
    }, None


def _source_index_to_dict(repo_idx: Any) -> dict[str, Any]:
    if isinstance(repo_idx, dict):
        return repo_idx
    if hasattr(repo_idx, "to_cache_dict"):
        return repo_idx.to_cache_dict()
    return {
        "tests_by_id": getattr(repo_idx, "tests_by_id", {}) or {},
        "test_files": getattr(repo_idx, "test_files", {}) or {},
    }


def apply_v52_structured_delta(
    *,
    repo_root: Path,
    canonical_p0: list[str],
    delta: dict[str, Any] | None,
    task_markdown: str = "",
    d_features_by_id: dict[str, dict[str, Any]] | None = None,
    displayed_candidate_ids: list[str] | None = None,
    rendered_repo_facts: list[dict[str, Any]] | None = None,
    source_index_payload: dict[str, Any] | None = None,
    source_index_cache_dir: Path | None = None,
    enable_t12c_verifier: bool = True,
    batch_threshold: int = 3,
    enable_t12c_v2_w6_contract: bool = False,
    legacy_t12c_v2_pre_audit: bool = False,
    allow_remove: bool = True,
    enable_extension_host_allowance: bool = False,
) -> dict[str, Any]:
    """Apply `v5.2` structured delta with AST/MRO canonicalization + `T12c` method-level static necessity guardrail.

    Records BOTH `p1_structured_only` (pure `T13a/T13b` contract) and final `p1` (`T13a/T13b + T12c`).
    """
    if delta is None:
        return {
            "p1": list(canonical_p0),
            "p1_structured_only": list(canonical_p0),
            "valid_add": [],
            "valid_add_structured_only": [],
            "t12c_rejected_add": [],
            "t12c_verdicts": [],
            "valid_remove": [],
            "dropped_invalid_add": [],
            "conflict_canceled": [],
            "structured_add": [],
            "structured_remove": [],
            "unsubstantiated_add": [],
            "unsubstantiated_remove": [],
            "json_backslash_repaired": False,
            "json_trailing_comma_repaired": False,
            "t12c_rejected_remove": [],
            "fallback_to_p0": True,
        }

    p0_set = set(canonical_p0)
    raw_add = list(delta.get("add") or [])
    raw_rem = list(delta.get("remove") or [])

    id_add = id_res.resolve_test_identity_list(repo_root, raw_add) if raw_add else {"canonical_p0": [], "records": []}
    norm_add = list(id_add["canonical_p0"])
    dropped_invalid = [
        r["raw"]
        for r in (id_add.get("records") or [])
        if r.get("status") not in {"VALID_SOURCE_TEST", "INHERITED_MRO_RESOLVED"}
    ]

    id_rem = id_res.resolve_test_identity_list(repo_root, raw_rem) if raw_rem else {"canonical_p0": []}
    rem_candidates = set(raw_rem) | set(id_rem["canonical_p0"])

    add_set = set(norm_add)
    conflicts = sorted(add_set & rem_candidates)
    valid_add_struct = sorted((add_set - set(conflicts)) - p0_set)
    valid_remove = sorted((rem_candidates - set(conflicts)) & p0_set)
    p1_struct_only = sorted((p0_set | set(valid_add_struct)) - set(valid_remove))

    verified_add = list(valid_add_struct)
    verified_remove = list(valid_remove)
    t12c_rejected_remove: list[str] = []
    if not allow_remove and valid_remove:
        t12c_rejected_remove.extend(valid_remove)
        verified_remove = []
    t12c_verdicts_out: list[dict[str, Any]] = []
    eff_batch_threshold = 1 if enable_t12c_v2_w6_contract else batch_threshold
    need_ast_features = enable_t12c_verifier and (
        len(valid_add_struct) >= eff_batch_threshold
        or (enable_t12c_v2_w6_contract and bool(verified_remove))
    )
    if need_ast_features:
        s_idx = source_index_payload
        d_feats_eff = d_features_by_id
        idx_obj = None
        if s_idx is None or d_feats_eff is None:
            idx_obj = build_or_load_source_index(
                repo_root,
                cache_dir=source_index_cache_dir,
                use_disk_cache=bool(source_index_cache_dir is not None),
            )
        if s_idx is None and idx_obj is not None:
            s_idx = _source_index_to_dict(idx_obj)
        if d_feats_eff is None and idx_obj is not None:
            bundle = extract_task_evidence(
                task_id="live_task",
                task_markdown=task_markdown or "",
                index=idx_obj,
                canonical_p0=list(canonical_p0),
            )
            f_rows, _ = extract_d_layer_structural_features(
                index=idx_obj,
                bundle=bundle,
                task_markdown=task_markdown or "",
                canonical_p0=list(canonical_p0),
                model_profile="v52",
            )
            d_feats_eff = {str(r["test_id"]): r for r in f_rows}
        if len(valid_add_struct) >= eff_batch_threshold:
            clues = extract_task_clues(task_markdown or "")
            verified_add, v_list = verify_candidate_additions(
                canonical_p0=list(canonical_p0),
                valid_add=valid_add_struct,
                task_clues=clues,
                d_features_by_id=d_feats_eff or {},
                displayed_candidate_ids=list(displayed_candidate_ids or []),
                rendered_repo_facts=list(rendered_repo_facts or []),
                source_index=s_idx or {},
                repo_root=repo_root,
                batch_threshold=eff_batch_threshold,
                same_file_cluster_min=(2 if enable_t12c_v2_w6_contract else 3),
            )
            if enable_t12c_v2_w6_contract:
                # Map canonical test_id -> normalized reason_type
                rt_by_cid: dict[str, str] = {}
                for sa in delta.get("structured_add") or []:
                    raw_id = str(sa.get("test_id") or "")
                    rt_val = str(sa.get("reason_type") or "")
                    rt_by_cid[raw_id] = rt_val
                    resolved_sa = id_res.resolve_test_identity_list(repo_root, [raw_id]).get("canonical_p0") or []
                    for c_id in resolved_sa:
                        rt_by_cid[str(c_id)] = rt_val
                p0_files_low = {c.split("::", 1)[0].lower() for c in p0_set if "::" in c}
                tmd_low = (task_markdown or "").lower()
                focal_mirror_leaves: set[str] = set()
                for s_it in getattr(clues, "explicit_symbols", None) or []:
                    s_lf = str(s_it.get("symbol") or "").rsplit(".", 1)[-1].lower().strip("_")
                    if len(s_lf) >= 4 and not s_lf.startswith("test_"):
                        focal_mirror_leaves.add(s_lf)
                for st_it in getattr(clues, "inferred_symbol_stems", None) or []:
                    st_lf = str(st_it.get("stem") or st_it.get("symbol") or "").lower().strip("_")
                    if len(st_lf) >= 4:
                        focal_mirror_leaves.add(st_lf)
                for bt_tok in re.findall(r"`([A-Za-z_][A-Za-z0-9_.]*)`", task_markdown or ""):
                    bt_lf = bt_tok.rsplit(".", 1)[-1].lower().strip("_")
                    if len(bt_lf) >= 4 and not bt_lf.startswith("test_"):
                        focal_mirror_leaves.add(bt_lf)

                coupled_files_in_batch = {
                    v_it.test_id.split("::", 1)[0]
                    for v_it in v_list
                    if v_it.task_contract_coupling
                }

                kept_v2: list[str] = []
                for vd in v_list:
                    rt_m = rt_by_cid.get(vd.test_id, "")
                    df_m = (d_feats_eff or {}).get(vd.test_id) or {}
                    fp_vd = vd.test_id.split("::", 1)[0]
                    has_coupled_same_file_sibling = fp_vd in coupled_files_in_batch
                    raw_m_leaf = vd.test_id.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
                    core_m_leaf = re.sub(r"^test_|_test$", "", raw_m_leaf).strip("_")
                    is_menu_exposed = bool(df_m.get("ac_menu_displayed"))
                    is_ac_indirect = bool(df_m.get("ac_indirect_hit"))
                    is_ac_h0_method = bool(df_m.get("ac_h0_method_cochange"))
                    is_rq4_dynamic = bool(df_m.get("rq4_dynamic_target_hit"))
                    is_exposed = bool(vd.in_top8_displayed or is_menu_exposed)
                    generic_meta_veto = bool(
                        enable_extension_host_allowance
                        and fp_vd.lower() not in p0_files_low
                        and is_generic_meta_test_file(fp_vd, tmd_low)
                    )
                    tf_raw_stem = Path(fp_vd.lower()).stem
                    if tf_raw_stem in {"tests", "test"} and len(Path(fp_vd).parts) >= 2:
                        tf_stem = re.sub(r"_tests$|^test_", "", Path(fp_vd.lower()).parent.name).strip("_")
                    else:
                        tf_stem = re.sub(r"^test_|_test$", "", tf_raw_stem).strip("_")
                    prod_leaf_map_s = (s_idx or {}).get("prod_by_leaf_lower") or {}
                    ast_prod_mod_leaf_mirror = False
                    if len(core_m_leaf) >= 4 and tf_stem and len(tf_stem) >= 3 and core_m_leaf in prod_leaf_map_s:
                        if tf_stem in tmd_low and core_m_leaf[:4] in tmd_low:
                            for p_ent in (prod_leaf_map_s.get(core_m_leaf) or [])[:8]:
                                p_rp = str((p_ent.get("rel_path") if isinstance(p_ent, dict) else getattr(p_ent, "rel_path", "")) or "")
                                if Path(p_rp.lower()).stem.strip("_") == tf_stem:
                                    ast_prod_mod_leaf_mirror = True
                                    break
                    has_top8_mirror_table_host = bool(
                        enable_extension_host_allowance
                        and vd.in_top8_displayed
                        and vd.true_param_or_shared_helper
                        and int(df_m.get("unified_pool_rank") or 999) <= 5
                        and int(df_m.get("eqrrf_channels_hit") or 0) >= 2
                        and (
                            float(df_m.get("a2_prod_to_test_module_match") or 0.0) >= 0.85
                            or (len(core_m_leaf) >= 4 and core_m_leaf in focal_mirror_leaves)
                            or ast_prod_mod_leaf_mirror
                        )
                    )
                    has_top8_indirect_binding = bool(
                        enable_extension_host_allowance
                        and (
                            (
                                vd.in_top8_displayed
                                and (
                                    int(df_m.get("fact_count_01") or 0) > 0
                                    or int(df_m.get("ch_call_rank") or 999) <= 35
                                    or (
                                        bool(df_m.get("has_mock_interception"))
                                        and int(df_m.get("eqrrf_channels_hit") or 0) >= 2
                                    )
                                )
                            )
                            or has_top8_mirror_table_host
                            or (is_exposed and (is_ac_indirect or is_rq4_dynamic))
                        )
                    )
                    in_qualified_d_pool = bool(
                        vd.in_d_pool
                        and (
                            "eqrrf_channels_hit" not in df_m
                            or (
                                int(df_m.get("eqrrf_channels_hit") or 0) >= 2
                                and (
                                    int(df_m.get("unified_pool_rank") or 999) <= 40
                                    or str(df_m.get("a_target_call_match") or "") == "exact_prod_binding"
                                )
                            )
                        )
                    )
                    rq4_non_exec_veto = bool(
                        enable_extension_host_allowance
                        and len(p0_set) >= 1
                        and (not is_exposed)
                        and bool(df_m.get("rq4_complete_traced"))
                        and bool(df_m.get("rq4_task_has_d1_hits"))
                        and (not bool(df_m.get("rq4_executed_any_focal_prod", True)))
                        and (not vd.true_param_or_shared_helper)
                    )
                    menu_same_file_non_table_veto = bool(
                        enable_extension_host_allowance
                        and len(p0_set) >= 1
                        and (not vd.in_top8_displayed)
                        and is_menu_exposed
                        and vd.same_file_as_p0
                        and (not vd.true_param_or_shared_helper)
                        and str(df_m.get("a_target_call_match") or "") != "exact_prod_binding"
                    )
                    large_newfile_flood_veto = bool(
                        enable_extension_host_allowance
                        and (not vd.same_file_as_p0)
                        and vd.same_file_add_count >= 5
                        and not (
                            vd.true_param_or_shared_helper
                            or (
                                vd.in_top8_displayed
                                and vd.task_contract_coupling
                                and int(df_m.get("unified_pool_rank") or 999) <= 3
                            )
                        )
                    )
                    eff_target_binding = bool(vd.direct_target_binding or has_top8_indirect_binding)
                    eff_nonempty_coupling = bool(
                        (vd.specific_contract_coupling and (is_exposed or in_qualified_d_pool))
                        or (
                            enable_extension_host_allowance
                            and is_exposed
                            and vd.true_param_or_shared_helper
                            and (rt_m == "in_place_case_or_param_extension" or vd.direct_target_binding)
                        )
                        or (
                            enable_extension_host_allowance
                            and is_exposed
                            and vd.direct_target_binding
                            and is_ac_h0_method
                        )
                        or (
                            enable_extension_host_allowance
                            and is_exposed
                            and (is_ac_indirect or is_rq4_dynamic)
                            and vd.uncovered_vs_p0
                        )
                    )
                    if len(p0_set) == 0:
                        empty_p0_ok = True if legacy_t12c_v2_pre_audit else bool(
                            rt_m == "signature_mock_or_call_migration"
                            or vd.task_contract_coupling
                            or (
                                vd.true_param_or_shared_helper
                                and (
                                    "unified_pool_rank" not in df_m
                                    or bool(df_m.get("ep_symbol_call"))
                                    or str(df_m.get("a_target_call_match") or "") == "exact_prod_binding"
                                    or int(df_m.get("unified_pool_rank") or 999) <= 5
                                    or has_coupled_same_file_sibling
                                )
                            )
                            or (
                                enable_extension_host_allowance
                                and is_exposed
                                and (vd.direct_target_binding or rt_m != "in_place_case_or_param_extension")
                                and (is_ac_indirect or is_rq4_dynamic or is_ac_h0_method)
                            )
                        )
                    else:
                        empty_p0_ok = True
                    ok_v2 = (
                        (not generic_meta_veto)
                        and (not rq4_non_exec_veto)
                        and (not menu_same_file_non_table_veto)
                        and (not large_newfile_flood_veto)
                        and eff_target_binding
                        and rt_m != "test_or_env_maintenance"
                        and (
                            empty_p0_ok
                            if len(p0_set) == 0
                            else eff_nonempty_coupling
                        )
                        and not (vd.redundant_same_file_sibling and not vd.in_top8_displayed)
                    )
                    vd_dict = vd.to_dict()
                    vd_dict["accepted_t12c_v2"] = ok_v2
                    t12c_verdicts_out.append(vd_dict)
                    if ok_v2:
                        kept_v2.append(vd.test_id)
                verified_add = kept_v2
            else:
                t12c_verdicts_out = [v.to_dict() for v in v_list]

        if enable_t12c_v2_w6_contract and verified_remove:
            disp_set = set(displayed_candidate_ids or [])
            ct_by_cid: dict[str, str] = {}
            for sr in delta.get("structured_remove") or []:
                raw_id = str(sr.get("test_id") or "")
                ct_val = str(sr.get("counterevidence_type") or "")
                ct_by_cid[raw_id] = ct_val
                resolved_sr = id_res.resolve_test_identity_list(repo_root, [raw_id]).get("canonical_p0") or []
                for c_id in resolved_sr:
                    ct_by_cid[str(c_id)] = ct_val
            if len(verified_remove) == len(p0_set) and len(p0_set) >= 10:
                verified_remove = list(verified_remove)
            else:
                kept_rem: list[str] = []
                for cid in verified_remove:
                    if cid not in disp_set:
                        t12c_rejected_remove.append(cid)
                        continue
                    df_c = (d_feats_eff or {}).get(cid) or {}
                    has_ep_call = bool(
                        df_c["base_p0_ep_symbol_call"]
                        if "base_p0_ep_symbol_call" in df_c
                        else df_c.get("ep_symbol_call")
                    )
                    blocked_by_ast_call = (
                        (ct_by_cid.get(cid) == "scope_or_target_mismatch" and has_ep_call)
                        if legacy_t12c_v2_pre_audit
                        else has_ep_call
                    )
                    if blocked_by_ast_call:
                        t12c_rejected_remove.append(cid)
                        continue
                    kept_rem.append(cid)
                verified_remove = kept_rem

    t12c_rejected = sorted(set(valid_add_struct) - set(verified_add))
    p1_final = sorted((p0_set | set(verified_add)) - set(verified_remove))

    return {
        "p1": p1_final,
        "p1_structured_only": p1_struct_only,
        "valid_add": sorted(verified_add),
        "valid_add_structured_only": valid_add_struct,
        "t12c_rejected_add": t12c_rejected,
        "t12c_rejected_remove": sorted(t12c_rejected_remove),
        "t12c_verdicts": t12c_verdicts_out,
        "valid_remove": sorted(verified_remove),
        "dropped_invalid_add": dropped_invalid,
        "conflict_canceled": conflicts,
        "structured_add": list(delta.get("structured_add") or []),
        "structured_remove": list(delta.get("structured_remove") or []),
        "unsubstantiated_add": list(delta.get("unsubstantiated_add") or []),
        "unsubstantiated_remove": list(delta.get("unsubstantiated_remove") or []),
        "json_backslash_repaired": bool(delta.get("json_backslash_repaired", False)),
        "json_trailing_comma_repaired": bool(delta.get("json_trailing_comma_repaired", False)),
        "fallback_to_p0": False,
    }


def export_sanitized_v52_gate_decisions_csv(
    *,
    phase0_dir: Path,
    phase1_summary_json: Path,
    output_csv: Path,
    router_name: str = "R3_DualLayer_v52",
) -> Path:
    """Export strictly public `(model, task_id, triggered, routed_arm)` OOF LORO Option-A gate table (0 host labels)."""
    inf_csv = phase0_dir / "v52-inference-features.csv"
    diag_csv = phase0_dir / "v52-diag-metadata.csv"
    audit_json = phase0_dir / "t11d-feature-audit.json"
    if not audit_json.is_file() or read_json(audit_json).get("overall_status") != "PASS":
        raise RuntimeError(f"Refusing to export v5.2 gate CSV without passed T11d audit: {audit_json}")
    if not phase1_summary_json.is_file():
        raise FileNotFoundError(f"Missing Phase 1 LORO summary JSON: {phase1_summary_json}")

    summary = read_json(phase1_summary_json)
    thr_by_repo = {
        str(r["held_out_repo"]): r
        for r in (summary.get("fold_thresholds") or [])
        if str(r.get("router")) == router_name
    }
    if len(thr_by_repo) != 7:
        raise RuntimeError(f"Expected 7 LORO fold thresholds for {router_name}, got {len(thr_by_repo)}")

    with inf_csv.open("r", encoding="utf-8", newline="") as fh:
        inf_rows = list(csv.DictReader(fh))
    with diag_csv.open("r", encoding="utf-8", newline="") as fh:
        c2_by_mt = {(r["model"], r["task_id"]): (r["c2_triggered"] == "True") for r in csv.DictReader(fh)}

    out_rows: list[dict[str, str]] = []
    for feat in sorted(inf_rows, key=lambda r: (r["model"], r["task_id"])):
        m = str(feat["model"])
        tid = str(feat["task_id"])
        ft = thr_by_repo[str(feat["repo"])]
        gate = CalibratedC2PlusT12aGate(
            empty_auth_threshold=float(ft["empty_auth_threshold"]),
            single_guard_threshold=float(ft["single_guard_threshold"]),
            enable_p2_nonempty_rescue=bool(ft["enable_p2_nonempty_rescue"]),
            enable_1b_bugfix_rescue=bool(ft["enable_1b_bugfix_rescue"]),
        )
        arm = select_evidence_arm(router_name, feat)
        wake = gate.should_wake(feat, c2_by_mt[(m, tid)]) and (arm != "P0")
        out_rows.append({
            "model": m,
            "task_id": tid,
            "triggered": "True" if wake else "False",
            "routed_arm": arm if wake else "P0",
        })

    output_csv.parent.mkdir(parents=True, exist_ok=True)
    with output_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["model", "task_id", "triggered", "routed_arm"])
        w.writeheader()
        w.writerows(out_rows)
    return output_csv


def load_sanitized_v52_gate_decisions(
    *,
    sanitized_gate_csv: Path,
    model_profile: str,
) -> dict[str, str]:
    """Fail-closed loader returning `{task_id: routed_arm}` for triggered tasks ONLY (`{model,task_id,triggered,routed_arm}`)."""
    if not sanitized_gate_csv.is_file():
        raise FileNotFoundError(f"Missing sanitized v5.2 gate CSV: {sanitized_gate_csv}")
    expected_cols = {"model", "task_id", "triggered", "routed_arm"}
    with sanitized_gate_csv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        cols = set(reader.fieldnames or [])
        forbidden = cols & _FORBIDDEN_GATE_HOST_COLUMNS
        if forbidden or cols != expected_cols:
            raise ValueError(
                f"Sanitized v5.2 gate CSV must have exact columns {sorted(expected_cols)} "
                f"(got {sorted(cols)}, forbidden={sorted(forbidden)})"
            )
        routed_by_tid: dict[str, str] = {}
        seen: set[str] = set()
        for row in reader:
            if str(row["model"]) != model_profile:
                continue
            tid = str(row["task_id"]).strip()
            if not tid:
                raise ValueError("Empty task_id in sanitized v5.2 gate CSV")
            if tid in seen:
                raise ValueError(f"Duplicate task_id {tid!r} for {model_profile!r} in {sanitized_gate_csv}")
            seen.add(tid)
            trig = str(row["triggered"]) == "True"
            arm = str(row["routed_arm"]).strip()
            if trig:
                if arm not in ALLOWED_ROUTED_EVIDENCE_ARMS:
                    raise ValueError(f"Triggered task {tid!r} has illegal routed_arm {arm!r}")
                routed_by_tid[tid] = arm
            else:
                if arm != "P0":
                    raise ValueError(f"Non-triggered task {tid!r} must have routed_arm='P0', got {arm!r}")
    if not routed_by_tid:
        raise ValueError(f"Zero triggered tasks for model {model_profile!r} in {sanitized_gate_csv}")
    return dict(sorted(routed_by_tid.items()))


def verify_assembled_v52_single_arm_prompt(
    *,
    item: dict[str, Any],
    materials_dir: Path,
    fact_refs_by_id: dict[str, dict[str, Any]] | None = None,
    rendered_repo_facts: list[dict[str, Any]] | None = None,
    rendered_cs_questions: list[dict[str, Any]] | None = None,
    locations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify assembled `arm_V52` prompt bytes, SHA-256, UTF-8 byte offsets, and visible spans."""
    errors: list[str] = []
    tid = str(item["task_id"])
    pf = materials_dir / f"arm_{V52_SINGLE_ARM}" / "tasks" / tid / "prompt.txt"
    if not pf.is_file():
        return {"ok": False, "errors": [f"missing_prompt_file:{V52_SINGLE_ARM}"]}
    pb = pf.read_bytes()
    expected_sha = (item.get("prompt_sha256_by_arm") or {}).get(V52_SINGLE_ARM)
    if hashlib.sha256(pb).hexdigest() != expected_sha:
        errors.append("prompt_sha256_mismatch")

    off = (item.get("prompt_offsets_by_arm") or {}).get(V52_SINGLE_ARM) or {}
    p_end = int(off.get("prefix_end_byte", -1))
    e_start = int(off.get("evidence_start_byte", -1))
    e_end = int(off.get("evidence_end_byte", -1))
    s_start = int(off.get("suffix_start_byte", -1))
    tot = int(off.get("total_bytes", -1))
    if not (0 < p_end == e_start < e_end == s_start < tot == len(pb)):
        errors.append("invalid_byte_offsets")
        return {"ok": False, "errors": errors}

    if off.get("base_json_span"):
        js, je = int(off["base_json_span"][0]), int(off["base_json_span"][1])
        try:
            parsed = json.loads(pb[js:je].decode("utf-8"))
            if not isinstance(parsed, dict) or "locations" not in parsed:
                errors.append("base_json_span_missing_locations")
        except Exception:
            errors.append("base_json_span_invalid_json")

    routed_arm = str(item.get("routed_evidence_arm") or "")
    ev_slice = pb[e_start:e_end]
    if ev_slice.startswith(b"\n"):
        ev_slice = ev_slice[1:]

    if (
        routed_arm == "S+Repo+CS"
        and fact_refs_by_id is not None
        and rendered_repo_facts is not None
        and rendered_cs_questions is not None
        and locations is not None
    ):
        vis = audit_visible_spans_from_utf8_bytes(
            s_repo_cs_bytes=ev_slice,
            displayed_candidate_ids=list(item.get("displayed_candidate_ids") or []),
            locations=locations,
            rendered_repo_facts=rendered_repo_facts,
            rendered_cs_questions=rendered_cs_questions,
            fact_refs_by_id=fact_refs_by_id,
        )
        if not vis["passed"]:
            errors.extend(f"assembled_visible_span:{e}" for e in vis["error_messages"])

    return {"ok": len(errors) == 0, "errors": errors}


def prepare_v52_single_arm_materials(
    *,
    stage1_model_root: Path,
    prompt_manifest_jsonl: Path,
    arms_text_jsonl: Path,
    t9d_audit_json: Path,
    sanitized_v52_gate_csv: Path,
    output_dir: Path,
    model_profile: str,
    fact_refs_jsonl: Path | None = None,
    ranker: str = "B0",
    k: int = 8,
    gate_policy_name: str = "OptionA_G_C2_Plus_T12a_LORO",
    router_policy_name: str = "R3_DualLayer_v52",
    include_prep_fixture_scope_hint: bool = False,
    prep_fixture_scope_no_delta_reuse: bool = False,
    seals_jsonl_override: Path | None = None,
    split_subdirs: tuple[tuple[str, str], ...] = (
        ("train157__A_stage1", "train_pos157"),
        ("train_neg40__A_stage1", "train_neg40"),
    ),
) -> dict[str, Any]:
    """Prepare single-arm `v5.2` (`T13a + T13b` on frozen `Q0` evidence) prompts & plan (`0` live model calls)."""
    spec = resolve_model_profile(model_profile)

    if not t9d_audit_json.is_file():
        raise FileNotFoundError(f"Missing T9d delivery audit report: {t9d_audit_json}")
    t9d_rep = read_json(t9d_audit_json)
    if t9d_rep.get("passed") is not True or int(t9d_rep.get("failed_configs") or 0) != 0:
        raise RuntimeError(f"T9d audit report did not pass: {t9d_audit_json}")
    actual_arms_sha = sha256_file(arms_text_jsonl)
    if str(t9d_rep.get("arms_text_sha256") or "") != actual_arms_sha:
        raise RuntimeError(
            f"arms-text.jsonl SHA-256 mismatch with T9d audit: expected {t9d_rep.get('arms_text_sha256')}, got {actual_arms_sha}"
        )
    t9d_audit_sha = sha256_file(t9d_audit_json)
    manifest_sha = sha256_file(prompt_manifest_jsonl)
    gate_csv_sha = sha256_file(sanitized_v52_gate_csv)

    routed_by_tid = load_sanitized_v52_gate_decisions(
        sanitized_gate_csv=sanitized_v52_gate_csv,
        model_profile=spec.profile_name,
    )
    selected_tids = list(routed_by_tid.keys())

    seals_f = seals_jsonl_override or (stage1_model_root / "native-train-seals.jsonl")
    if not seals_f.is_file():
        raise FileNotFoundError(f"Missing sealed P0 file: {seals_f}")
    seals_by_tid: dict[str, dict[str, Any]] = {}
    for ln in seals_f.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            rec = json.loads(ln)
            seals_by_tid[str(rec["task_id"])] = rec

    target_meta_by_tid: dict[str, dict[str, Any]] = {}
    dataset_by_tid: dict[str, str] = {}
    for sub, dname in split_subdirs:
        pf = stage1_model_root / sub / "plan.json"
        if pf.is_file():
            for tgt in read_json(pf).get("targets") or []:
                tid_t = str(tgt["task_id"])
                target_meta_by_tid[tid_t] = tgt
                dataset_by_tid[tid_t] = dname

    man_by_tid: dict[str, dict[str, Any]] = {}
    for ln in prompt_manifest_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["model"]) == spec.profile_name and str(r["ranker"]) == ranker and int(r["k"]) == k:
                man_by_tid[str(r["task_id"])] = r

    arms_by_tid: dict[str, dict[str, str]] = {}
    for ln in arms_text_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["model"]) == spec.profile_name and str(r["ranker"]) == ranker and int(r["k"]) == k:
                arms_by_tid[str(r["task_id"])] = dict(r["arm_texts"])

    refs_by_id: dict[str, dict[str, Any]] | None = None
    if fact_refs_jsonl is not None and fact_refs_jsonl.is_file():
        refs_by_id = {}
        for ln in fact_refs_jsonl.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                rr = json.loads(ln)
                refs_by_id[str(rr["ref_id"])] = rr

    output_dir.mkdir(parents=True, exist_ok=True)
    plan_items: list[dict[str, Any]] = []
    hash_rows: list[dict[str, Any]] = []

    for tid in selected_tids:
        seal_rec = seals_by_tid.get(tid)
        if not seal_rec or seal_rec.get("sealed") is not True:
            raise RuntimeError(f"Unsealed or missing Stage-1 P0 for {spec.profile_name}/{tid}")
        if seal_rec.get("model_profile") != spec.profile_name:
            raise RuntimeError(f"Cross-model P0 rejected for {tid}: {seal_rec.get('model_profile')}")
        dset = dataset_by_tid.get(tid) or str(seal_rec.get("dataset") or "")
        allowed_partitions = {dname for _, dname in split_subdirs} | set(ALLOWED_TRAIN_DATASETS)
        if dset not in allowed_partitions:
            raise RuntimeError(f"Illegal partition {dset!r} for {tid}; allowed={sorted(allowed_partitions)}")
        if tid not in target_meta_by_tid or tid not in man_by_tid or tid not in arms_by_tid:
            raise KeyError(f"Missing Stage-1 metadata or frozen Q0 manifest/arms for ({spec.profile_name}, {tid})")

        routed_arm = routed_by_tid[tid]
        tdir = Path(target_meta_by_tid[tid]["task_dir"])
        tmd_path = tdir / "experiment-inputs/task.md"
        task_md = tmd_path.read_text(encoding="utf-8")
        task_md_sha = sha256_file(tmd_path)
        p0 = list(seal_rec.get("canonical_p0") or [])
        p0_sha = hashlib.sha256(
            json.dumps(p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        man = man_by_tid[tid]
        atxts = arms_by_tid[tid]
        sec_offs = (man.get("section_offsets") or {}).get(routed_arm)

        eff_prep_hint = (
            include_prep_fixture_scope_hint
            and (
                not prep_fixture_scope_no_delta_reuse
                or ("05_PREP_FIXTURE_SCOPE" in (atxts.get(routed_arm) or ""))
            )
        )
        ptxt, poff = render_v52_selective_prompt_with_offsets(
            routed_evidence_arm=routed_arm,
            task_markdown=task_md,
            canonical_p0=p0,
            evidence_block=atxts[routed_arm],
            section_offsets=sec_offs,
            include_prep_fixture_scope_hint=eff_prep_hint,
        )
        p_file = output_dir / f"arm_{V52_SINGLE_ARM}" / "tasks" / tid / "prompt.txt"
        p_file.parent.mkdir(parents=True, exist_ok=True)
        p_file.write_text(ptxt, encoding="utf-8")

        hash_rows.append({
            "model_profile": spec.profile_name,
            "task_id": tid,
            "dataset": dset,
            "arm": V52_SINGLE_ARM,
            "routed_evidence_arm": routed_arm,
            "prompt_bytes": int(poff["total_bytes"]),
            "prompt_sha256": poff["full_prompt_sha256"],
            "locations_sha256": str(man["locations_sha256"]),
            "p0_sha256": p0_sha,
        })

        item = {
            "task_id": tid,
            "dataset": dset,
            "stage1_task_dir": str(tdir),
            "base_sha": str(man.get("base_sha") or seal_rec.get("base_sha") or ""),
            "task_md_sha256": task_md_sha,
            "p0_sha256": p0_sha,
            "canonical_p0": p0,
            "routed_evidence_arm": routed_arm,
            "displayed_candidate_ids": list(man.get("displayed_candidate_ids") or []),
            "rendered_repo_facts": list(man.get("rendered_repo_facts") or []),
            "locations_sha256": str(man["locations_sha256"]),
            "arm_execution_order": [V52_SINGLE_ARM],
            "prompt_sha256_by_arm": {V52_SINGLE_ARM: poff["full_prompt_sha256"]},
            "prompt_bytes_by_arm": {V52_SINGLE_ARM: int(poff["total_bytes"])},
            "prompt_offsets_by_arm": {V52_SINGLE_ARM: poff},
            "unique_prompt_sha_count": 1,
        }

        v_locs = None
        if refs_by_id is not None and atxts.get("L"):
            m_j = re.search(r"```json\n(.*?)\n```", atxts["L"], flags=re.DOTALL)
            if m_j:
                v_locs = json.loads(m_j.group(1)).get("locations")
        vres = verify_assembled_v52_single_arm_prompt(
            item=item,
            materials_dir=output_dir,
            fact_refs_by_id=refs_by_id,
            rendered_repo_facts=list(man.get("rendered_repo_facts") or []),
            rendered_cs_questions=list(man.get("rendered_cs_questions") or []),
            locations=v_locs,
        )
        if not vres["ok"]:
            raise RuntimeError(f"Post-assembly v5.2 prompt verification failed for {tid}: {vres['errors'][:5]}")

        plan_items.append(item)

    hashes_csv = output_dir / "canonical-prompt-hashes.csv"
    with hashes_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(hash_rows[0].keys()))
        w.writeheader()
        w.writerows(hash_rows)

    pilot_ids_path = output_dir / "pilot-ids.json"
    write_json(pilot_ids_path, selected_tids)

    manifest = {
        "schema": V52_PLAN_SCHEMA,
        "contract_version": V52_CONTRACT_VERSION,
        "evidence_mode": V52_EVIDENCE_MODE,
        "addition_verifier_version": ADDITION_VERIFIER_VERSION,
        "analyzer_version": ANALYZER_VERSION,
        "created_at": now_utc(),
        "live_model_calls_made": 0,
        "model_profile": spec.profile_name,
        "gate_policy_name": gate_policy_name,
        "router_policy_name": router_policy_name,
        "sanitized_v52_gate_csv_sha256": gate_csv_sha,
        "ranker": ranker,
        "k": k,
        "question_policy": "Q0",
        "code_commit": _get_git_head_sha(),
        "t9d_audit_path": str(t9d_audit_json),
        "t9d_audit_sha256": t9d_audit_sha,
        "arms_text_sha256": actual_arms_sha,
        "prompt_manifest_sha256": manifest_sha,
        "canonical_prompt_hashes_sha256": sha256_file(hashes_csv),
        "stage2_budget": {
            "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
            "reminder_tokens": list(REMINDER_TOKENS_S2),
            "timeout_seconds": TIMEOUT_SECONDS_S2,
        },
        "tool_config": {
            "codex_ephemeral": True,
            "workspace_readonly": True,
            "network_disabled": True,
        },
        "task_count": len(plan_items),
        "arms": [V52_SINGLE_ARM],
        "planned_logical_arm_runs": len(plan_items),
        "planned_unique_physical_runs": len(plan_items),
        "items": plan_items,
    }
    write_json(output_dir / "v52-plan.json", manifest)
    return manifest
