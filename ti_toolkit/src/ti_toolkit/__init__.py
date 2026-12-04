"""ti_toolkit: Reusable AST test structuring, 10-field parameter fitting & bounded Agent reader."""
from .ast_index import PortableSourceIndex, extract_fast10_records
from .bundle import build_bundle, validate_bundle
from .caching import build_bases_parallel, build_or_load_base_corpus, load_cached_corpus
from .constants import (
    ALL_STATIC_15_FIELDS,
    ALL_STATIC_18_FIELDS,
    CORE_FIELDS,
    EXTENDED_STATIC_FIELDS,
    MAINTENANCE_FIELDS,
    VERSION,
    WEIGHT_PRESETS,
    resolve_weights,
)
from .fitting import (
    calibrate_single_field_recall,
    extract_feature_matrix,
    fit_coordinate_ascent,
    fit_leave_one_repo_out,
    fit_unified_joint,
    grouped_split,
    has_numpy,
    load_feature_cache,
    map_recalls_to_integer_weights,
    normalize_weights,
    save_feature_cache,
)
from .maintenance import MaintenanceExtractor
from .query import extract_query_clauses, tokens
from .scoring import (
    compute_statistics,
    json_pointer_get,
    match_document,
    project_fast10_record,
    project_full18_record,
    rank_documents,
    score_document,
    vectorize,
)
from .static_ti import StaticTIExtractor

__all__ = [
    "ALL_STATIC_15_FIELDS",
    "ALL_STATIC_18_FIELDS",
    "CORE_FIELDS",
    "EXTENDED_STATIC_FIELDS",
    "MAINTENANCE_FIELDS",
    "MaintenanceExtractor",
    "PortableSourceIndex",
    "StaticTIExtractor",
    "VERSION",
    "WEIGHT_PRESETS",
    "build_bases_parallel",
    "build_bundle",
    "build_or_load_base_corpus",
    "calibrate_single_field_recall",
    "compute_statistics",
    "extract_fast10_records",
    "extract_feature_matrix",
    "extract_query_clauses",
    "fit_coordinate_ascent",
    "fit_leave_one_repo_out",
    "fit_unified_joint",
    "grouped_split",
    "has_numpy",
    "json_pointer_get",
    "load_cached_corpus",
    "load_feature_cache",
    "map_recalls_to_integer_weights",
    "match_document",
    "normalize_weights",
    "project_fast10_record",
    "project_full18_record",
    "rank_documents",
    "resolve_weights",
    "save_feature_cache",
    "score_document",
    "tokens",
    "validate_bundle",
    "vectorize",
]
