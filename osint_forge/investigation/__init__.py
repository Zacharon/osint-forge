"""Provenance-preserving investigative assistant over fictional case files.

Educational, analyst-facing and fixture-only: no live sources, no model calls,
no real people or accounts. See docs/INVESTIGATIVE_ASSISTANT.md.
"""

from .graph import CaseGraph, load_case_file
from .matching import match_mention, resolve_mention
from .model import (
    ActionDenied,
    IdempotencyConflict,
    InvalidRequest,
    InvestigationError,
    NotFound,
    Principal,
    StateConflict,
    TransientToolError,
)
from .service import InvestigationService, export_evidence_bundle

__all__ = [
    "ActionDenied",
    "CaseGraph",
    "IdempotencyConflict",
    "InvalidRequest",
    "InvestigationError",
    "InvestigationService",
    "NotFound",
    "Principal",
    "StateConflict",
    "TransientToolError",
    "export_evidence_bundle",
    "load_case_file",
    "match_mention",
    "resolve_mention",
]
