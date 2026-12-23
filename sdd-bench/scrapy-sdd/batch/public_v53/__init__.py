"""Shared zero-oracle formal contract, test semantic modeler, and obligation matrix for v5.3 (`F0 / F0+ / F1 / F1+`).

Mounted read-only at `/run/v53-spec` across ALL four experimental arms.
Contains ZERO machine solver / verification code (which lives exclusively in `public_v53_verify`
and is physically unmounted in `F0` and `F1`).
"""
from __future__ import annotations

SPEC_ENGINE_VERSION = "public-v53-spec-v2.1"

from .contracts import (
    ALLOWED_FORMALIZABILITY_TIERS,
    ALLOWED_SOURCE_KINDS,
    CONTRACT_SCHEMA_VERSION,
    validate_contract_document,
)
from .identity import (
    apply_delta_to_p0,
    resolve_test_identities,
)
from .obligations import (
    ALLOWED_CLAUSE_TERMINAL_STATES,
    ALLOWED_EXTENSION_STATES,
    ALLOWED_IMPACT_STATES,
    MAX_SEARCH_ITERATIONS,
    OBLIGATION_SCHEMA_VERSION,
    compute_joint_update_decision,
    init_obligation_matrix,
    summarize_obligation_matrix,
    update_obligation_matrix,
)
from .test_modeler import (
    TEST_MODEL_SCHEMA_VERSION,
    model_tests_for_contract,
)

__all__ = [
    "SPEC_ENGINE_VERSION",
    "CONTRACT_SCHEMA_VERSION",
    "TEST_MODEL_SCHEMA_VERSION",
    "OBLIGATION_SCHEMA_VERSION",
    "MAX_SEARCH_ITERATIONS",
    "ALLOWED_SOURCE_KINDS",
    "ALLOWED_FORMALIZABILITY_TIERS",
    "ALLOWED_IMPACT_STATES",
    "ALLOWED_EXTENSION_STATES",
    "ALLOWED_CLAUSE_TERMINAL_STATES",
    "validate_contract_document",
    "model_tests_for_contract",
    "compute_joint_update_decision",
    "init_obligation_matrix",
    "update_obligation_matrix",
    "summarize_obligation_matrix",
    "resolve_test_identities",
    "apply_delta_to_p0",
]
