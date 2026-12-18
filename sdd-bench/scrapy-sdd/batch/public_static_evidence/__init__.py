"""Zero-oracle task-conditioned static evidence extractor for v5.1.

Strictly reads only public task text (`task.md`) and the pre-task `base` repository
source tree. Never imports benchmark packages, executes repository code, runs tests,
or consults target diffs / post-hoc changed-file lists / host gold labels.
"""
from __future__ import annotations

ANALYZER_VERSION = "public-static-evidence-v5.1.4"

from .task_clues import TaskClues, extract_task_clues
from .source_index import RepoSourceIndex, build_or_load_source_index
from .analyzers import TaskEvidenceBundle, extract_task_evidence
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

__all__ = [
    "ANALYZER_VERSION",
    "EVIDENCE_MODE_LOCATIONS_RELATIONS",
    "FACT_RULE_VERSION",
    "FEATURE_RULE_VERSION",
    "TaskClues",
    "extract_task_clues",
    "RepoSourceIndex",
    "build_or_load_source_index",
    "TaskEvidenceBundle",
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
]
