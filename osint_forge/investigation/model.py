"""Shared types, errors and limits for the investigative assistant."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

_ACTOR_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


PrincipalKind = Literal["human", "agent"]

# Tool limits. Requests above a cap are refused, not silently clamped.
MAX_DEPTH_CAP = 8
MAX_EXPANSIONS_CAP = 50_000
DEFAULT_MAX_EXPANSIONS = 5_000
MAX_RETRIEVAL_LIMIT = 100
MAX_STEP_ATTEMPTS = 3

QUESTION_KINDS = {"funds_path", "outflows", "resolve_mention"}
RETRIEVAL_KINDS = {"organization", "account", "transfer", "source", "assertion"}

# Actions this assistant never performs, for any principal. They are refused with a receipt.
FORBIDDEN_ACTIONS = {
    "live_fetch",
    "deanonymize",
    "identify_person",
    "monitor_target",
    "export_raw_sources",
    "bulk_attribution",
    "contact_subject",
}
# Actions only a human principal may take.
HUMAN_ONLY_ACTIONS = {"ingest_case", "review"}

JOB_TERMINAL = {"succeeded", "failed", "cancelled", "approved", "rejected"}
STEPS = ("resolve", "search", "assess", "compose")


@dataclass(frozen=True)
class Principal:
    """Caller identity as declared by the adapter.

    Local CLI and in-process adapters cannot authenticate a person. The kind is
    fixed by the adapter (the agent adapter always says "agent"), which is what
    keeps human-only actions human-only; the actor_id is a label, not proof.
    """

    kind: PrincipalKind
    actor_id: str

    def __post_init__(self) -> None:
        if self.kind not in {"human", "agent"}:
            raise InvalidRequest(f"unsupported principal kind: {self.kind!r}")
        if not isinstance(self.actor_id, str) or not _ACTOR_ID.fullmatch(self.actor_id):
            raise InvalidRequest("actor_id must be 1-64 characters of letters, digits, '_', '.', ':' or '-'")


class InvestigationError(Exception):
    code = "investigation_error"


class InvalidRequest(InvestigationError):
    code = "invalid_request"


class ActionDenied(InvestigationError):
    code = "denied"


class StateConflict(InvestigationError):
    code = "conflict"


class IdempotencyConflict(StateConflict):
    code = "idempotency_conflict"


class NotFound(InvestigationError):
    code = "not_found"


class DatabaseUnavailable(InvestigationError):
    code = "database_error"


class TransientToolError(InvestigationError):
    """A step failure worth retrying (timeouts, locked resources)."""

    code = "transient"


class SimulatedCrash(Exception):
    """Test-only fault: aborts the run mid-step, bypassing retry handling (like a killed process)."""
