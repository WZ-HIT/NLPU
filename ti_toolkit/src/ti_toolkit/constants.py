"""Canonical field definitions, scoring defaults, and calibrated weight presets."""
from __future__ import annotations

VERSION = "0.1.0"

FACTS_FIELDS = (
    "assertions",
    "assignments",
    "calls",
    "conditions",
    "mock",
    "parameters",
)

CORE_FIELDS = (
    "identity",
    "path",
    "owner",
    "dependencies",
    "facts.assertions",
    "facts.assignments",
    "facts.calls",
    "facts.conditions",
    "facts.mock",
    "facts.parameters",
)

MAINTENANCE_CATEGORIES = (
    "annotations",
    "inheritance",
    "context_calls",
    "imports",
    "guards",
)

MAINTENANCE_FIELDS = tuple(f"maintenance.{c}" for c in MAINTENANCE_CATEGORIES)

EXTENDED_STATIC_FIELDS = (
    "inputs",
    "operations",
    "environment_mock",
)

ALL_STATIC_15_FIELDS = CORE_FIELDS + MAINTENANCE_FIELDS
ALL_STATIC_18_FIELDS = CORE_FIELDS + EXTENDED_STATIC_FIELDS + MAINTENANCE_FIELDS

PAGE1_TOP_KEYS = ("identity", "path", "owner", "dependencies", "facts")
PAGE1_FIELDS = CORE_FIELDS
PAGE2_FIELDS = EXTENDED_STATIC_FIELDS + MAINTENANCE_FIELDS + (
    "location",
    "evidence",
    "uncertainties",
    "extraction",
)

SORTS = ("field-bm25-v1", "tfidf", "id")
DEFAULT_BM25_K1 = 1.2
DEFAULT_BM25_B = 0.75
DEFAULT_FIELD_WEIGHT = 1.0

DEFAULT_PAGE_LIMIT = 8
DEFAULT_MAX_BYTES = 6000
MIN_MAX_BYTES = 4096
HARD_MAX_BYTES = 12000
FRAGMENT_TRIGGER_BYTES = 2400
FRAGMENT_CHUNK_CHARS = 300
DEFAULT_SNIPPET_CHARS = 120

# Calibrated and reference weight presets for the 10 core static fields.
WEIGHT_PRESETS: dict[str, dict[str, float]] = {
    "uniform": {field: 1.0 for field in CORE_FIELDS},
    "b0_manual": {
        "identity": 8.0,
        "path": 5.0,
        "owner": 5.0,
        "dependencies": 2.0,
        "facts.assertions": 3.0,
        "facts.assignments": 2.0,
        "facts.calls": 4.0,
        "facts.conditions": 1.0,
        "facts.mock": 4.0,
        "facts.parameters": 1.0,
    },
    # Single-field PR-macro Recall@100 calibrated across 4 repos (224 positive PRs), mapped to 1..8.
    "g_four_repo_recall100": {
        "identity": 7.0,
        "path": 4.0,
        "owner": 2.0,
        "dependencies": 5.0,
        "facts.assertions": 4.0,
        "facts.assignments": 4.0,
        "facts.calls": 8.0,
        "facts.conditions": 2.0,
        "facts.mock": 1.0,
        "facts.parameters": 2.0,
    },
    # Coordinate-ascent joint fit across 4 repos (non-negative, mean=1).
    "b2_unified_4repo": {
        "identity": 1.3601443955410313,
        "path": 0.609257111553761,
        "owner": 0.3357072473063173,
        "dependencies": 0.0,
        "facts.assertions": 1.0470629089069794,
        "facts.assignments": 0.15498711215533684,
        "facts.calls": 1.1919135904666234,
        "facts.conditions": 0.6555473439557301,
        "facts.mock": 2.857142857142857,
        "facts.parameters": 1.788237432971364,
    },
    # Coordinate-ascent joint fit on Ansible + Matplotlib + pandas (Scrapy held out, mean=1).
    "b2_leave_scrapy_out": {
        "identity": 1.7167381974248928,
        "path": 0.0,
        "owner": 1.0729613733905579,
        "dependencies": 0.4291845493562232,
        "facts.assertions": 0.6437768240343348,
        "facts.assignments": 0.4291845493562232,
        "facts.calls": 1.7167381974248928,
        "facts.conditions": 0.2145922746781116,
        "facts.mock": 0.8583690987124464,
        "facts.parameters": 2.918454935622318,
    },
}


def resolve_weights(
    preset_or_mapping: str | dict[str, float] | None = None,
    *,
    default_weight: float = DEFAULT_FIELD_WEIGHT,
) -> dict[str, float]:
    """Return a clean weight dictionary from a preset name or custom mapping."""
    if preset_or_mapping is None:
        return dict(WEIGHT_PRESETS["b2_unified_4repo"])
    if isinstance(preset_or_mapping, str):
        if preset_or_mapping not in WEIGHT_PRESETS:
            raise ValueError(
                f"Unknown weight preset {preset_or_mapping!r}; "
                f"available: {', '.join(sorted(WEIGHT_PRESETS))}"
            )
        return dict(WEIGHT_PRESETS[preset_or_mapping])
    weights = {str(k): float(v) for k, v in preset_or_mapping.items()}
    for field in CORE_FIELDS:
        weights.setdefault(field, float(default_weight))
    return weights
