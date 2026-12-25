"""Zero-oracle task-conditioned static evidence extractor for v5.1.

Strictly reads only public task text (`task.md`) and the pre-task `base` repository
source tree. Never imports benchmark packages, executes repository code, runs tests,
or consults target diffs / post-hoc changed-file lists / host gold labels.
"""
from __future__ import annotations

ANALYZER_VERSION = "public-static-evidence-v5.1.4"

from .task_clues import TaskClues, extract_task_clues
from .source_index import RepoSourceIndex, build_or_load_source_index
from .analyzers import TaskEvidenceBundle, ensure_bundle_covers_candidates, extract_task_evidence
from .renderer import RenderedEvidencePair, render_equal_source_ls_pair
from .location_renderer import (
    EVIDENCE_MODE_LOCATIONS_RELATIONS,
    RenderedLocationPair,
    build_locations,
    canonical_json_bytes,
    pack_relations,
    project_fact,
    render_location_pair,
    validate_location_relation_payload,
)
from .structural_features import (
    FEATURE_RULE_VERSION,
    extract_d_layer_structural_features,
)
from .structural_facts import (
    FACT_RULE_VERSION,
    extract_task_structural_facts,
)
from .candidate_comparison import (
    COMPARISON_RULE_VERSION,
    ALLOWED_COMPARISON_KINDS,
    build_task_candidate_comparisons,
)
from .testing_heuristics import (
    HEURISTICS_RULE_VERSION,
    FROZEN_HEURISTIC_TEMPLATES,
    build_testing_heuristics,
    validate_comparison_and_heuristics,
)
from .eligibility_evidence import (
    ELIGIBILITY_EVIDENCE_VERSION,
    extract_task_eligibility_evidence,
)
from .addition_verifier import (
    ADDITION_VERIFIER_VERSION,
    MethodAdditionVerdict,
    verify_candidate_additions,
)
from .constraint_renderer import (
    ALLOWED_F_TEMPLATES,
    CONSTRAINT_RENDERER_VERSION,
    DEFAULT_BASE_S_MAX_BYTES,
    DEFAULT_MAX_QUESTIONS,
    DEFAULT_TOTAL_MAX_BYTES,
    DISABLED_ROUND1_TEMPLATES,
    FIVE_ARMS,
    FROZEN_QUESTION_TEXT_BY_CLAUSE,
    FiveArmRenderResult,
    audit_visible_spans_from_utf8_bytes,
    render_five_arm_evidence_blocks,
)

__all__ = [
    "ANALYZER_VERSION",
    "EVIDENCE_MODE_LOCATIONS_RELATIONS",
    "FACT_RULE_VERSION",
    "FEATURE_RULE_VERSION",
    "COMPARISON_RULE_VERSION",
    "ALLOWED_COMPARISON_KINDS",
    "ALLOWED_F_TEMPLATES",
    "HEURISTICS_RULE_VERSION",
    "FROZEN_HEURISTIC_TEMPLATES",
    "ELIGIBILITY_EVIDENCE_VERSION",
    "ADDITION_VERIFIER_VERSION",
    "MethodAdditionVerdict",
    "verify_candidate_additions",
    "CONSTRAINT_RENDERER_VERSION",
    "DEFAULT_BASE_S_MAX_BYTES",
    "DEFAULT_MAX_QUESTIONS",
    "DEFAULT_TOTAL_MAX_BYTES",
    "DISABLED_ROUND1_TEMPLATES",
    "FIVE_ARMS",
    "FROZEN_QUESTION_TEXT_BY_CLAUSE",
    "FiveArmRenderResult",
    "TaskClues",
    "extract_task_clues",
    "RepoSourceIndex",
    "build_or_load_source_index",
    "TaskEvidenceBundle",
    "ensure_bundle_covers_candidates",
    "extract_task_evidence",
    "RenderedEvidencePair",
    "render_equal_source_ls_pair",
    "RenderedLocationPair",
    "build_locations",
    "canonical_json_bytes",
    "pack_relations",
    "project_fact",
    "render_location_pair",
    "validate_location_relation_payload",
    "extract_d_layer_structural_features",
    "extract_task_structural_facts",
    "build_task_candidate_comparisons",
    "build_testing_heuristics",
    "validate_comparison_and_heuristics",
    "extract_task_eligibility_evidence",
    "audit_visible_spans_from_utf8_bytes",
    "render_five_arm_evidence_blocks",
]
