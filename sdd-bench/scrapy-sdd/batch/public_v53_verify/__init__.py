"""Isolated machine formal verification package for v5.3 (`F0+` and `F1+` ONLY).

Mounted read-only at `/run/v53-verify` ONLY in `F0+` and `F1+` containers.
Physically unmounted (and asserted absent by container entrypoint) in `F0` and `F1`.
"""
from __future__ import annotations

VERIFY_ENGINE_VERSION = "public-v53-verify-v2.1"

from .verifier import (
    VERIFICATION_REPORT_SCHEMA,
    run_machine_verification,
)

__all__ = [
    "VERIFY_ENGINE_VERSION",
    "VERIFICATION_REPORT_SCHEMA",
    "run_machine_verification",
]
