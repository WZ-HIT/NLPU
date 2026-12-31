"""Zero-oracle task-conditioned static evidence extractor for v5.1.

Strictly reads only public task text (`task.md`) and the pre-task `base` repository
source tree. Never imports benchmark packages, executes repository code, runs tests,
or consults target diffs / post-hoc changed-file lists / host gold labels.
"""
from __future__ import annotations

ANALYZER_VERSION = "public-static-evidence-v5.1.4"

from .task_clues import TaskClues, extract_task_clues
from .source_index import RepoSourceIndex, build_or_load_source_index
from .analyzers import (
    TaskEvidenceBundle,
    discover_unified_single_pool_candidates,
    ensure_bundle_covers_candidates,
    extract_task_evidence,
    extract_unified_task_evidence_and_features,
)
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
from .implicit_constraints import (
    DEFAULT_CONTRACT_CARD_MAX_BYTES,
    IMPLICIT_SPEC_VERSION,
    BaseProdImplicitSpec,
    audit_contract_card_hygiene,
    compute_implicit_enriched_eqrrf_ranks,
    enrich_task_clues_with_implicit_spec,
    extract_base_prod_implicit_spec,
    render_implicit_production_contract_card,
)
from .suite_convention import (
    ALL_CANDIDATE_FEATURE_NAMES,
    AXIS_A_FEATURE_NAMES,
    AXIS_B_FEATURE_NAMES,
    DEFAULT_SUITE_CONVENTION_CARD_MAX_BYTES,
    FORBIDDEN_CONFOUNDER_FEATURES,
    SUITE_CONVENTION_VERSION,
    CandidateConventionProfile,
    SuiteConventionModel,
    aggregate_topk_pr_convention_features,
    assert_zero_confounder_features,
    audit_suite_convention_card_hygiene,
    extract_task_convention_context,
    inspect_test_file_suite_topology,
    render_suite_convention_card,
    score_candidate_convention_profile,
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
from .indirect_call_bridge import (
    INDIRECT_BRIDGE_VERSION,
    IndirectCallHit,
    build_or_get_tree_test_indirect_index,
    discover_indirect_call_candidates,
    trace_upward_prod_entrypoints,
)
from .git_cochange_history import (
    GIT_COCHANGE_VERSION,
    PreTaskCoChangeLedger,
    TemporalLeakageError,
    extract_pre_task_cochange_signals,
)
from .dynamic_coverage_bridge import (
    DYNAMIC_BRIDGE_VERSION,
    UNIVERSAL_CONTAINER_TRACER_SCRIPT,
    DynamicCoverageHit,
    TaskDynamicTraceLedger,
    build_tracer_symbol_interval_map,
    discover_dynamic_coverage_candidates,
    load_sealed_trace_bundle_ledger,
    make_unavailable_dynamic_ledger,
    select_pre_task_target_test_files_for_tracing,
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
    "DEFAULT_CONTRACT_CARD_MAX_BYTES",
    "IMPLICIT_SPEC_VERSION",
    "BaseProdImplicitSpec",
    "audit_contract_card_hygiene",
    "compute_implicit_enriched_eqrrf_ranks",
    "enrich_task_clues_with_implicit_spec",
    "extract_base_prod_implicit_spec",
    "render_implicit_production_contract_card",
    "ALL_CANDIDATE_FEATURE_NAMES",
    "AXIS_A_FEATURE_NAMES",
    "AXIS_B_FEATURE_NAMES",
    "DEFAULT_SUITE_CONVENTION_CARD_MAX_BYTES",
    "FORBIDDEN_CONFOUNDER_FEATURES",
    "SUITE_CONVENTION_VERSION",
    "CandidateConventionProfile",
    "SuiteConventionModel",
    "aggregate_topk_pr_convention_features",
    "assert_zero_confounder_features",
    "audit_suite_convention_card_hygiene",
    "extract_task_convention_context",
    "inspect_test_file_suite_topology",
    "render_suite_convention_card",
    "score_candidate_convention_profile",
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
    "discover_unified_single_pool_candidates",
    "ensure_bundle_covers_candidates",
    "extract_task_evidence",
    "extract_unified_task_evidence_and_features",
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
    "INDIRECT_BRIDGE_VERSION",
    "IndirectCallHit",
    "build_or_get_tree_test_indirect_index",
    "discover_indirect_call_candidates",
    "trace_upward_prod_entrypoints",
    "GIT_COCHANGE_VERSION",
    "PreTaskCoChangeLedger",
    "TemporalLeakageError",
    "extract_pre_task_cochange_signals",
    "DYNAMIC_BRIDGE_VERSION",
    "UNIVERSAL_CONTAINER_TRACER_SCRIPT",
    "DynamicCoverageHit",
    "TaskDynamicTraceLedger",
    "build_tracer_symbol_interval_map",
    "discover_dynamic_coverage_candidates",
    "load_sealed_trace_bundle_ledger",
    "make_unavailable_dynamic_ledger",
    "select_pre_task_target_test_files_for_tracing",
]
