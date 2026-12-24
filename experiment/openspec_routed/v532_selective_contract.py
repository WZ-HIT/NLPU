"""v5.3.2 Phase 3.2: Selective Stage-2 Review Contract, Prompt Symmetry Auditor & Delta Parser.

Designs the symmetric Stage-2 review protocol shared identically across `{A, B, C, D}`:
- `A` (`parser_profile="v2.1"`, `mount_mode="spec_only"`) and `C` (`"v2.2"`, `"spec_only"`) receive
  byte-identical prompts (`prompt_sha256(A) == prompt_sha256(C)`).
- `B` (`parser_profile="v2.1"`, `mount_mode="spec_and_verify"`) and `D` (`"v2.2"`, `"spec_and_verify"`)
  receive byte-identical prompts (`prompt_sha256(B) == prompt_sha256(D)`).
- Inference-visible `|P0|` protocol (`==0` active recovery allowing `[]`; `==1` default protection
  requiring 3-point `independence_from_p0`; `>=2` behavior-grouped per-method check).
- 6-type `UNKNOWN_*` guidance table (never acts as exclusion counterevidence; max 1 targeted gap check).
- Physical `source_ref` line-range validation in `/workspace` + structured delta parser recording BOTH
  `p1` (gated) and `p1_unfiltered_ids` (pre-gate) plus quarantined reasons.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

from .v52_structured_contract import (
    ALLOWED_ADD_REASON_TYPES,
    ALLOWED_REMOVE_COUNTEREVIDENCE_TYPES,
    _repair_invalid_json_backslashes_in_strings,
)

BATCH_DIR = Path(__file__).resolve().parents[2] / "sdd-bench/scrapy-sdd/batch"
if str(BATCH_DIR) not in sys.path:
    sys.path.insert(0, str(BATCH_DIR))

from public_v53.identity import resolve_test_identities  # type: ignore
from public_v532.unknown_taxonomy import UNKNOWN_NEXT_ACTIONS  # type: ignore

V532_RULES_V1 = "v532-selective-rules-v1"
V532_RULES_V2 = "v532-selective-rules-v2"
SUPPORTED_V532_RULES_VERSIONS: tuple[str, ...] = (V532_RULES_V1, V532_RULES_V2)
V532_RULES_VERSION = V532_RULES_V2
V532_STAGE2_PLAN_SCHEMA = "v532-stage2-factorial-plan-v1"
V532_STAGE2_ARMS: tuple[str, ...] = ("A", "B", "C", "D")
V532_OPTIONAL_CTRL_ARM = "F1_plus_v21_ctrl"
ALLOWED_GATE_POLICIES: tuple[str, ...] = ("G0", "G1", "G2")

ALLOWED_EDIT_LOCATIONS: tuple[str, ...] = (
    "local_assertion",
    "parametrize_table",
    "callsite_or_mock",
    "fixture_or_setup",
    "decorator_or_env",
    "shared_helper",
)
_ALLOWED_EDIT_LOCATIONS: frozenset[str] = frozenset(ALLOWED_EDIT_LOCATIONS)

V532_ARM_SPECS: dict[str, dict[str, str]] = {
    "A": {"parser_profile": "v2.1", "mount_mode": "spec_only", "rules_version": V532_RULES_VERSION},
    "B": {"parser_profile": "v2.1", "mount_mode": "spec_and_verify", "rules_version": V532_RULES_VERSION},
    "C": {"parser_profile": "v2.2", "mount_mode": "spec_only", "rules_version": V532_RULES_VERSION},
    "D": {"parser_profile": "v2.2", "mount_mode": "spec_and_verify", "rules_version": V532_RULES_VERSION},
}

_FORBIDDEN_HOST_TERMS: tuple[str, ...] = (
    "HOST-ten-repo-labels",
    "test_intentions",
    "gold_test",
    "positive_pool",
    "negative_pool",
    "train_neg40",
    "v53_phase3_v22_plan",
    "exact_match_p0",
)

_SOURCE_REF_PARSE_RE = re.compile(
    r"^\s*(?P<path>[A-Za-z0-9_./\-]+\.py)(?::L?(?P<start>\d+)(?:\s*-\s*L?(?P<end>\d+))?)?\s*$"
)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def _sha256_text(txt: str) -> str:
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()


def _unknown_guidance_block() -> str:
    lines = [
        "| `unknown_type` | Meaning | Bounded Next Action (max 1 targeted check within 3-iter / 120k budget) |",
        "|---|---|---|",
    ]
    for ut, action in UNKNOWN_NEXT_ACTIONS.items():
        meaning = {
            "UNKNOWN_TARGET": "Target callsite unresolved/ambiguous or non-matching test anchor",
            "UNKNOWN_ARGUMENT": "Argument/default/parametrize binding incomplete or dynamic",
            "UNKNOWN_ASSERTION": "Assertion unlinked, wrapper/derived projection unmodeled, or Step-2 baseline mismatch",
            "UNKNOWN_REQUIREMENT": "Ambiguous/unformalizable clause or contradictory new spec",
            "UNKNOWN_DEPENDENCY": "Mock/callback/async/non-Python/C-extension dependency",
            "UNKNOWN_TIMEOUT": "Solver timeout",
        }[ut]
        lines.append(f"| `{ut}` | {meaning} | {action} |")
    lines.append(
        "\n**Strict Rule**: `UNKNOWN_*` NEVER proves a test is unaffected, NEVER supports `remove`, "
        "and does NOT authorize ending investigation early. Inspect the relevant source lines directly once "
        "within your remaining budget before deciding."
    )
    return "\n".join(lines)


def _p0_cardinality_protocol_block(p0_count: int) -> str:
    if p0_count == 0:
        return (
            "### `|P0| = 0` Protocol (Empty Initial Draft — Active Gap Recovery)\n"
            "- Actively check whether any existing test exhibits: (a) direct conflict with an existing assertion, "
            "(b) weak assertion failing to reject violating behavior, or (c) an explicit in-place extension duty "
            "in a canonical `@parametrize` table or dedicated test method.\n"
            "- **Allowed outcome**: Returning `\"add\": []` is completely valid when this task introduces a net-new "
            "feature, new option, or compatible default requiring newly authored tests. NEVER force an addition "
            "just because a clause is uncovered."
        )
    if p0_count == 1:
        return (
            "### `|P0| = 1` Protocol (Single-Method Initial Draft — Default Protection)\n"
            "- Treat the existing single method in `P0` as the default primary owner. Do NOT add another method "
            "merely because it lives in the same file/class, shares an import/helper, or uses a similar name.\n"
            "- Every `add` entry when `|P0| = 1` MUST include a non-empty `\"independence_from_p0\"` object with "
            "all three explicit points:\n"
            "  1. `\"distinct_behavior_scenario\"`: What independent behavior scenario does this candidate test?\n"
            "  2. `\"why_p0_cannot_cover\"`: Why can the method already in `P0` NOT absorb this edit duty?\n"
            "  3. `\"concrete_edit_required\"`: What exact line/assertion/parameter in this candidate must change?"
        )
    return (
        f"### `|P0| = {p0_count}` Protocol (Multi-Method Initial Draft — Behavior-Grouped Review)\n"
        "- Group methods in `P0` and any candidate methods by behavior clause / call target.\n"
        "- Check for: (a) sibling tests sharing a helper where only the shared helper needs editing, "
        "(b) genuine multi-method API/signature migrations, and (c) redundant or unsubstantiated candidates.\n"
        "- Every `add` or `remove` requires individual method-level `/workspace` evidence (`source_ref`)."
    )


def render_v532_stage2_prompt(
    *,
    arm: str,
    task_markdown: str,
    canonical_p0: list[str],
    rules_version: str = V532_RULES_VERSION,
) -> str:
    """Render capability-matched Stage-2 prompt.

    Guarantees exact byte identity:
    - `render_v532_stage2_prompt(arm="A", ...) == render_v532_stage2_prompt(arm="C", ...)`
    - `render_v532_stage2_prompt(arm="B", ...) == render_v532_stage2_prompt(arm="D", ...)`
    """
    if arm not in V532_ARM_SPECS:
        raise ValueError(f"Unsupported v5.3.2 arm: {arm!r}")
    if rules_version not in SUPPORTED_V532_RULES_VERSIONS:
        raise ValueError(f"Unsupported rules_version: {rules_version!r}")

    has_verify = V532_ARM_SPECS[arm]["mount_mode"] == "spec_and_verify"
    p0_count = len(canonical_p0)
    p0_block = "\n".join(f"- `{cid}`" for cid in canonical_p0) if canonical_p0 else "- *(empty list `[]`)*"

    if has_verify:
        tool_section = (
            "## Available Read-Only Tools\n\n"
            "1. **Specification & Modeling CLI** (`/run/v53-spec/v53_tool.py`):\n"
            "   - `python3 /run/v53-spec/v53_tool.py validate-contract --contract /scratch/contract.json --repository /workspace --out /scratch/validated_contract.json`\n"
            "   - `python3 /run/v53-spec/v53_tool.py model-tests --repository /workspace --tests-json /scratch/candidates.json --contract /scratch/validated_contract.json --out /scratch/test_models.json`\n"
            "   - `python3 /run/v53-spec/v53_tool.py init-obligations --contract /scratch/validated_contract.json --repository /workspace --p0-json /task-input/p0.json --out /scratch/obligation_matrix.json`\n"
            "   - `python3 /run/v53-spec/v53_tool.py update-obligations --matrix /scratch/obligation_matrix.json --updates /scratch/updates.json --advance-iteration`\n"
            "2. **Machine Formal Verifier CLI** (`/run/v53-verify/v53_verify.py`):\n"
            "   - `python3 /run/v53-verify/v53_verify.py check --repository /workspace --contract /scratch/validated_contract.json --models /scratch/test_models.json --matrix /scratch/obligation_matrix.json --out /scratch/verification_report.json`\n"
            "   - Pass `--runtime /run/fv-runtime` when `/run/fv-runtime` exists to enable Z3.\n"
            "   - Run up to **3 bounded search-model-verify iterations** total; read the saved report JSON from `/scratch/verification_report.json` when stdout reports `truncated_stdout: true`.\n"
        )
        decision_bridge = (
            "- Use machine verdicts (`PROVEN_CONFLICT`, `FINITE_SAMPLE_CONFLICT_WITNESS`, `WEAK_ASSERTION`, "
            "`DISJOINT_SCOPE`, `UNKNOWN_*`) strictly as evidence alongside direct `/workspace` reads.\n"
            "- `PROVEN_CONFLICT` on a `P0` method protects it unless direct source refutation proves a modeling error.\n"
            "- `HYPOTHETICAL_CONFLICT_NO_OLD_MODEL` is degraded evidence (no explicit `Old` model): re-check source before acting."
        )
    else:
        tool_section = (
            "## Available Read-Only Tools\n\n"
            "1. **Specification & Modeling CLI** (`/run/v53-spec/v53_tool.py`):\n"
            "   - `python3 /run/v53-spec/v53_tool.py validate-contract --contract /scratch/contract.json --repository /workspace --out /scratch/validated_contract.json`\n"
            "   - `python3 /run/v53-spec/v53_tool.py model-tests --repository /workspace --tests-json /scratch/candidates.json --contract /scratch/validated_contract.json --out /scratch/test_models.json`\n"
            "   - `python3 /run/v53-spec/v53_tool.py init-obligations --contract /scratch/validated_contract.json --repository /workspace --p0-json /task-input/p0.json --out /scratch/obligation_matrix.json`\n"
            "   - `python3 /run/v53-spec/v53_tool.py update-obligations --matrix /scratch/obligation_matrix.json --updates /scratch/updates.json --advance-iteration`\n"
            "   - Run up to **3 bounded search-model-analyze iterations** total; analyze the validated contract and modeled call-origin/assertion structures directly against `/workspace`.\n"
        )
        decision_bridge = (
            "- Analyze the validated contract clauses and modeled test call-origin/assertion structures directly "
            "against `/workspace` (reporting `\"verification_status\": \"MANUAL_SPEC_ANALYSIS\"` when citing manual checks).\n"
            "- Preserve `P0` methods supported by direct conflict evidence unless source refutation proves otherwise."
        )

    indep_example = (
        '      "independence_from_p0": {\n'
        '        "distinct_behavior_scenario": "Tests invalid-mode error path rather than default happy path.",\n'
        '        "why_p0_cannot_cover": "The single P0 test asserts default valid-mode output only.",\n'
        '        "concrete_edit_required": "Update expected exception type on lines 124-126."\n'
        "      },\n"
        if p0_count == 1
        else ""
    )

    add_reasons_str = ", ".join(f"`{r}`" for r in ALLOWED_ADD_REASON_TYPES)
    rem_reasons_str = ", ".join(f"`{r}`" for r in ALLOWED_REMOVE_COUNTEREVIDENCE_TYPES)
    edit_locs_str = ", ".join(f"`{loc}`" for loc in ALLOWED_EDIT_LOCATIONS)
    edit_location_bullet = (
        f"- **Edit location tag (`edit_location`)**: Descriptive tag indicating where the test edit occurs; "
        f"use one of {edit_locs_str} (metadata tag; substantive acceptance depends on `test_id`, `clause_id`, "
        "`reason_type`, `source_ref`, `independence_from_p0`, and `evidence`).\n"
        if rules_version == V532_RULES_V2
        else ""
    )

    prompt = (
        "# Stage-2 Selective Formal Test Update Verification Review (v5.3.2)\n\n"
        "You are reviewing an initial method-level test localization draft (`P0`) for a software engineering task.\n"
        "The repository at `/workspace` is the pre-task base snapshot (read-only). Do NOT run tests.\n"
        "Budget: **120k tokens**, max **3 bounded iterations**.\n\n"
        "## Public Task Description\n\n"
        f"{task_markdown.strip()}\n\n"
        "## Initial Sealed Draft (`P0`, count = "
        f"{p0_count})\n\n"
        f"{p0_block}\n\n"
        f"{tool_section}\n"
        "## Shared Review Protocol & Guardrails\n\n"
        f"{_p0_cardinality_protocol_block(p0_count)}\n\n"
        "### Symmetric Null Hypothesis & Modification Necessity Gate\n"
        "- Being selected for review does NOT imply `P0` is wrong or incomplete. Returning `\"add\": []` and "
        "`\"remove\": []` is preferred whenever `/workspace` evidence is insufficient or ambiguous.\n"
        f"- **Every `add`** must justify exactly one `reason_type`: {add_reasons_str}.\n"
        f"{edit_location_bullet}"
        "- **Two-dimensional check on `remove`**: Separate `Impact(t, C)` (existing inputs/assertions affected) from "
        "`Extension(t, C)` (in-place extension ownership). Remove a `P0` method ONLY with concrete `/workspace` "
        f"counterevidence (`counterevidence_type`: {rem_reasons_str}) AND `\"extension_duty_excluded\": true`.\n"
        "- **Anti-Sibling-Flood**: Never bulk-add sibling test methods merely for sharing a file/class/import/helper.\n"
        f"{decision_bridge}\n\n"
        "### Typed `UNKNOWN_*` Handling (Same Rule Across All Arms)\n"
        f"{_unknown_guidance_block()}\n\n"
        "### Required Sidecar Audit Log\n"
        "- Before answering, write a compact JSON array to `/scratch/candidate_audit_log.json` recording each inspected "
        "candidate (`test_id`, `clause_id`, `action`: `keep|add|remove|skip`, `unknown_type`, `source_ref`, `note`).\n\n"
        "## Final Output Contract (JSON ONLY)\n\n"
        "Output ONLY a single valid JSON object as your final message (use plain text in strings, avoiding unescaped backslashes):\n"
        "```json\n"
        "{\n"
        '  "add": [\n'
        "    {\n"
        '      "test_id": "relative/test_file.py::TestClass.test_method",\n'
        '      "clause_id": "C1",\n'
        '      "reason_type": "direct_behavior_or_contract_conflict",\n'
        '      "source_ref": "relative/test_file.py:L120-L134",\n'
        '      "verification_status": "PROVEN_CONFLICT",\n'
        '      "edit_location": "local_assertion",\n'
        f"{indep_example}"
        '      "evidence": "Calls target foo(-1) and asserts legacy return value -1."\n'
        "    }\n"
        "  ],\n"
        '  "remove": [\n'
        "    {\n"
        '      "test_id": "relative/test_file.py::test_existing_in_p0",\n'
        '      "clause_id": "C1",\n'
        '      "counterevidence_type": "scope_or_target_mismatch",\n'
        '      "source_ref": "relative/test_file.py:L45-L52",\n'
        '      "verification_status": "DISJOINT_SCOPE",\n'
        '      "extension_duty_excluded": true,\n'
        '      "counterevidence": "Exercises async client only; task modifies sync client."\n'
        "    }\n"
        "  ],\n"
        '  "notes": "Brief summary (empty add/remove when P0 holds)."\n'
        "}\n"
        "```\n"
    )
    return prompt


def audit_v532_prompt_symmetry(
    *,
    task_markdown: str,
    canonical_p0: list[str],
    rules_version: str = V532_RULES_VERSION,
) -> dict[str, Any]:
    """Verify exact byte equality `A == C`, `B == D`, enum coverage (v2), and zero forbidden host-only terms."""
    prompts = {
        arm: render_v532_stage2_prompt(
            arm=arm,
            task_markdown=task_markdown,
            canonical_p0=canonical_p0,
            rules_version=rules_version,
        )
        for arm in V532_STAGE2_ARMS
    }
    shas = {arm: _sha256_text(txt) for arm, txt in prompts.items()}
    leaked: list[str] = []
    missing_edit_locations: list[str] = []
    for arm, txt in prompts.items():
        low = txt.lower()
        for term in _FORBIDDEN_HOST_TERMS:
            if term.lower() in low:
                leaked.append(f"{arm}:{term}")
        if rules_version == V532_RULES_V2:
            for loc in ALLOWED_EDIT_LOCATIONS:
                if f"`{loc}`" not in txt:
                    missing_edit_locations.append(f"{arm}:{loc}")
    ac_equal = shas["A"] == shas["C"]
    bd_equal = shas["B"] == shas["D"]
    ok = ac_equal and bd_equal and not leaked and not missing_edit_locations
    return {
        "ok": ok,
        "rules_version": rules_version,
        "prompt_sha256_by_arm": shas,
        "a_eq_c": ac_equal,
        "b_eq_d": bd_equal,
        "forbidden_terms_found": leaked,
        "missing_edit_locations": missing_edit_locations,
    }


def validate_physical_source_ref(repo_root: Path, source_ref: str) -> tuple[bool, str | None, dict[str, Any] | None]:
    """Verify `relative/path.py:Lstart-Lend` physically exists in `repo_root` with valid line range."""
    raw = str(source_ref or "").strip()
    if not raw or raw.lower() in {"n/a", "na", "none", "null", "unknown", "tbd", "-"}:
        return False, "placeholder_or_empty_source_ref", None
    m = _SOURCE_REF_PARSE_RE.match(raw)
    if not m:
        return False, "invalid_source_ref_format", None
    rel = m.group("path").replace("\\", "/").lstrip("./")
    if ".." in Path(rel).parts:
        return False, "path_traversal_source_ref", None
    full_p = (repo_root / rel)
    try:
        if not full_p.is_file() or not full_p.resolve().is_relative_to(repo_root.resolve()):
            return False, "source_ref_file_not_found", None
        n_lines = len(full_p.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return False, "source_ref_unreadable", None

    start_s = m.group("start")
    end_s = m.group("end")
    if start_s is not None:
        s_line = int(start_s)
        e_line = int(end_s) if end_s is not None else s_line
        if s_line < 1 or e_line < s_line or s_line > max(1, n_lines) or e_line > max(1, n_lines):
            return False, f"source_ref_line_out_of_range:{s_line}-{e_line}/{n_lines}", None
        return True, None, {"rel_path": rel, "start_line": s_line, "end_line": e_line, "file_lines": n_lines}
    return True, None, {"rel_path": rel, "start_line": None, "end_line": None, "file_lines": n_lines}


def _extract_json_object_text(raw_text: str) -> tuple[dict[str, Any] | None, str | None]:
    txt = (raw_text or "").strip()
    if not txt:
        return None, "empty_response"
    candidates = [txt]
    fenced = list(_JSON_FENCE_RE.finditer(txt))
    if fenced:
        candidates.insert(0, fenced[-1].group(1).strip())
    # Fallback balanced braces scan from last '{'
    last_l = txt.rfind("{")
    last_r = txt.rfind("}")
    if 0 <= last_l < last_r:
        candidates.append(txt[last_l : last_r + 1])

    last_err = "no_json_object"
    for cand in candidates:
        for attempt in (cand, _repair_invalid_json_backslashes_in_strings(cand)):
            try:
                obj = json.loads(attempt)
                if isinstance(obj, dict) and ("add" in obj or "remove" in obj):
                    return obj, None
            except json.JSONDecodeError as exc:
                last_err = str(exc)
    return None, last_err


def _has_valid_independence(item: dict[str, Any]) -> tuple[bool, str | None]:
    ind = item.get("independence_from_p0")
    if not isinstance(ind, dict):
        return False, "missing_independence_from_p0_for_single_p0"
    for req_k in ("distinct_behavior_scenario", "why_p0_cannot_cover", "concrete_edit_required"):
        val = str(ind.get(req_k) or "").strip()
        if len(val) < 8:
            return False, f"empty_or_trivial_{req_k}"
    return True, None


def parse_and_apply_v532_structured_delta(
    *,
    repo_root: Path,
    canonical_p0: list[str],
    raw_text: str,
    gate_policy: str = "G1",
) -> dict[str, Any]:
    """Parse, validate, and apply v5.3.2 structured Stage-2 delta, logging gated & unfiltered outputs.

    `gate_policy`:
    - `"G0"`: exact original Phase 3.5 gate (`invalid_edit_location` hard-blocks before `source_ref`/`independence_from_p0`).
    - `"G1"` (default): decouple descriptive `edit_location` tags from candidate validity while enforcing all substantive checks.
    - `"G2"`: unfiltered canonical `test_id`-resolved predictions (`p1 == p1_unfiltered_ids`), still recording G1 diagnostics.
    """
    if gate_policy not in ALLOWED_GATE_POLICIES:
        raise ValueError(f"Unsupported gate_policy: {gate_policy!r}; expected one of {ALLOWED_GATE_POLICIES}")

    p0_clean = sorted(set(str(x) for x in canonical_p0))
    p0_set = set(p0_clean)
    p0_len = len(p0_clean)

    parsed_obj, parse_err = _extract_json_object_text(raw_text)
    if parsed_obj is None:
        return {
            "ok": False,
            "gate_policy": gate_policy,
            "parse_error": parse_err,
            "p0_count": p0_len,
            "p1": list(p0_clean),
            "p1_unfiltered_ids": list(p0_clean),
            "valid_add": [],
            "valid_remove": [],
            "valid_add_records": [],
            "valid_remove_records": [],
            "unfiltered_add": [],
            "unfiltered_remove": [],
            "quarantined_add": [],
            "quarantined_remove": [],
            "non_canonical_edit_locations": [],
            "notes": "",
        }

    raw_adds = parsed_obj.get("add") if isinstance(parsed_obj.get("add"), list) else []
    raw_rems = parsed_obj.get("remove") if isinstance(parsed_obj.get("remove"), list) else []
    notes = str(parsed_obj.get("notes") or "")[:1000]

    unfiltered_add_ids: list[str] = []
    valid_add_ids: list[str] = []
    valid_add_records: list[dict[str, Any]] = []
    quarantined_add: list[dict[str, Any]] = []
    non_canonical_edit_locs: list[dict[str, str]] = []

    for entry in raw_adds:
        if not isinstance(entry, dict):
            quarantined_add.append({"entry": entry, "reason": "add_entry_not_dict"})
            continue
        raw_tid = str(entry.get("test_id") or "").strip()
        if not raw_tid:
            quarantined_add.append({"entry": entry, "reason": "missing_test_id"})
            continue
        id_res = resolve_test_identities(repo_root, [raw_tid])
        c_ids = id_res.get("canonical_ids") or []
        if not c_ids:
            quarantined_add.append({"raw_test_id": raw_tid, "reason": "unresolved_test_id"})
            continue
        cid = str(c_ids[0])
        if cid not in unfiltered_add_ids:
            unfiltered_add_ids.append(cid)
        if cid in p0_set:
            continue

        clause_id = str(entry.get("clause_id") or "").strip()
        reason_type = str(entry.get("reason_type") or "").strip()
        source_ref = str(entry.get("source_ref") or "").strip()
        ver_status = str(entry.get("verification_status") or "").strip()
        edit_loc = str(entry.get("edit_location") or "").strip()
        in_enum = bool(edit_loc) and (edit_loc in _ALLOWED_EDIT_LOCATIONS)
        canonical_edit_loc = edit_loc if in_enum else None
        evidence = str(entry.get("evidence") or "").strip()

        q_reason: str | None = None
        ref_meta: dict[str, Any] | None = None
        if not clause_id:
            q_reason = "missing_clause_id"
        elif reason_type not in ALLOWED_ADD_REASON_TYPES:
            q_reason = f"invalid_reason_type:{reason_type}"
        elif len(evidence) < 8:
            q_reason = "empty_or_trivial_evidence"
        elif gate_policy == "G0" and edit_loc and not in_enum:
            q_reason = f"invalid_edit_location:{edit_loc}"
        else:
            ref_ok, ref_err, ref_meta = validate_physical_source_ref(repo_root, source_ref)
            if not ref_ok:
                q_reason = ref_err
            elif p0_len == 1:
                ind_ok, ind_err = _has_valid_independence(entry)
                if not ind_ok:
                    q_reason = ind_err

        if q_reason is not None:
            quarantined_add.append({"test_id": cid, "raw_test_id": raw_tid, "reason": q_reason})
            continue

        if edit_loc and not in_enum:
            non_canonical_edit_locs.append({"test_id": cid, "edit_location": edit_loc})

        if cid not in valid_add_ids:
            valid_add_ids.append(cid)
            rec = {
                "test_id": cid,
                "clause_id": clause_id,
                "reason_type": reason_type,
                "source_ref": source_ref,
                "source_ref_meta": ref_meta,
                "verification_status": ver_status,
                "edit_location": edit_loc or None,
                "edit_location_canonical": canonical_edit_loc,
                "edit_location_in_enum": in_enum,
                "evidence": evidence[:500],
            }
            if p0_len == 1:
                rec["independence_from_p0"] = entry.get("independence_from_p0")
            valid_add_records.append(rec)

    unfiltered_rem_ids: list[str] = []
    valid_rem_ids: list[str] = []
    valid_rem_records: list[dict[str, Any]] = []
    quarantined_rem: list[dict[str, Any]] = []

    for entry in raw_rems:
        if not isinstance(entry, dict):
            quarantined_rem.append({"entry": entry, "reason": "remove_entry_not_dict"})
            continue
        raw_tid = str(entry.get("test_id") or "").strip()
        if not raw_tid:
            quarantined_rem.append({"entry": entry, "reason": "missing_test_id"})
            continue
        id_res = resolve_test_identities(repo_root, [raw_tid])
        c_ids = id_res.get("canonical_ids") or []
        if not c_ids:
            quarantined_rem.append({"raw_test_id": raw_tid, "reason": "unresolved_test_id"})
            continue
        cid = str(c_ids[0])
        if cid not in p0_set:
            quarantined_rem.append({"test_id": cid, "reason": "not_in_p0"})
            continue
        if cid not in unfiltered_rem_ids:
            unfiltered_rem_ids.append(cid)

        clause_id = str(entry.get("clause_id") or "").strip()
        ce_type = str(entry.get("counterevidence_type") or "").strip()
        source_ref = str(entry.get("source_ref") or "").strip()
        ver_status = str(entry.get("verification_status") or "").strip()
        ext_excl = entry.get("extension_duty_excluded")
        ce_text = str(entry.get("counterevidence") or "").strip()

        q_reason = None
        ref_meta = None
        if not clause_id:
            q_reason = "missing_clause_id"
        elif ce_type not in ALLOWED_REMOVE_COUNTEREVIDENCE_TYPES:
            q_reason = f"invalid_counterevidence_type:{ce_type}"
        elif ext_excl is not True:
            q_reason = "extension_duty_not_explicitly_excluded"
        elif len(ce_text) < 8:
            q_reason = "empty_or_trivial_counterevidence"
        else:
            ref_ok, ref_err, ref_meta = validate_physical_source_ref(repo_root, source_ref)
            if not ref_ok:
                q_reason = ref_err

        if q_reason is not None:
            quarantined_rem.append({"test_id": cid, "raw_test_id": raw_tid, "reason": q_reason})
            continue

        if cid not in valid_rem_ids:
            valid_rem_ids.append(cid)
            valid_rem_records.append({
                "test_id": cid,
                "clause_id": clause_id,
                "counterevidence_type": ce_type,
                "source_ref": source_ref,
                "source_ref_meta": ref_meta,
                "verification_status": ver_status,
                "extension_duty_excluded": True,
                "counterevidence": ce_text[:500],
            })

    p1_gated = sorted((p0_set - set(valid_rem_ids)) | set(valid_add_ids))
    p1_unfiltered = sorted((p0_set - set(unfiltered_rem_ids)) | set(unfiltered_add_ids))
    if gate_policy == "G2":
        eff_p1 = list(p1_unfiltered)
        eff_valid_add = sorted(set(unfiltered_add_ids) - p0_set)
        eff_valid_rem = sorted(set(unfiltered_rem_ids) & p0_set)
    else:
        eff_p1 = p1_gated
        eff_valid_add = sorted(valid_add_ids)
        eff_valid_rem = sorted(valid_rem_ids)
    return {
        "ok": True,
        "gate_policy": gate_policy,
        "parse_error": None,
        "p0_count": p0_len,
        "p1": eff_p1,
        "p1_unfiltered_ids": p1_unfiltered,
        "valid_add": eff_valid_add,
        "valid_remove": eff_valid_rem,
        "valid_add_records": valid_add_records,
        "valid_remove_records": valid_rem_records,
        "unfiltered_add": sorted(unfiltered_add_ids),
        "unfiltered_remove": sorted(unfiltered_rem_ids),
        "quarantined_add": quarantined_add,
        "quarantined_remove": quarantined_rem,
        "non_canonical_edit_locations": non_canonical_edit_locs,
        "notes": notes,
    }
