"""Documented agent capability over the same service commands the human CLI uses.

The adapter always acts as an ``agent`` principal. It exposes no review or
ingest tool: those are human-only. Calling a name outside ``TOOL_SPECS`` goes
through the shared policy gate and is refused with a receipt.
"""

from __future__ import annotations

from typing import Any

from osint_forge.provenance import stable_hash

from .model import InvestigationError, Principal
from .service import InvestigationService

_QUESTION = {"type": "object", "description": "funds_path {from,to,max_depth}, outflows {entity} or resolve_mention {assertion_id}"}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "investigation.ask",
        "version": "1",
        "read_only": False,
        "description": "Submit and run one question against an ingested fictional case. Same key + payload returns the original job.",
        "input_schema": {"type": "object", "required": ["case_id", "question", "idempotency_key"], "properties": {"case_id": {"type": "string"}, "question": _QUESTION, "idempotency_key": {"type": "string", "maxLength": 128}}},
    },
    {
        "name": "investigation.status",
        "version": "1",
        "read_only": True,
        "description": "Return job state, finding and finding_hash.",
        "input_schema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}},
    },
    {
        "name": "investigation.cancel",
        "version": "1",
        "read_only": False,
        "description": "Request cancellation; takes effect before the next step. Finished jobs refuse.",
        "input_schema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}},
    },
    {
        "name": "investigation.trace",
        "version": "1",
        "read_only": True,
        "description": "Redacted step trace (ids, hashes, counts; no source text).",
        "input_schema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}},
    },
    {
        "name": "investigation.retrieve",
        "version": "1",
        "read_only": True,
        "description": "Typed retrieval: kind in organization|account|transfer|source|assertion, optional exact filters and text.",
        "input_schema": {"type": "object", "required": ["case_id", "kind"], "properties": {"case_id": {"type": "string"}, "kind": {"type": "string"}, "filters": {"type": "object"}, "text": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}},
    },
    {
        "name": "investigation.replay",
        "version": "1",
        "read_only": True,
        "description": "Rebuild from durable case state and confirm the finding hash reproduces.",
        "input_schema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}},
    },
    {
        "name": "investigation.export",
        "version": "1",
        "read_only": True,
        "description": "Export the finding as source_records / evidence_links / uncertainty_assessments.",
        "input_schema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}},
    },
]
_NAMES = {spec["name"] for spec in TOOL_SPECS}


class AgentToolAdapter:
    def __init__(self, service: InvestigationService, principal: Principal) -> None:
        if principal.kind != "agent":
            raise ValueError("AgentToolAdapter acts only as an agent principal")
        self.service = service
        self.principal = principal

    def call(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            args = dict(args or {})
        except (TypeError, ValueError):
            if name in _NAMES:
                return {"ok": False, "error": {"code": "invalid_request", "message": "arguments must be a JSON object"}}
            args = {"malformed_arguments": args}  # still denied and logged below, with its own hash
        try:
            if name not in _NAMES:
                action = name.split(".", 1)[-1]
                # Forbidden and human-only actions are refused here with their specific reason.
                self.service.request_action(self.principal, action, args)
                # The caller-chosen name is kept only as a hash; the receipt action is a fixed code.
                self.service.deny(self.principal, "unlisted_tool", "tool not offered to agents", {"tool_hash": stable_hash(name)})
            return {"ok": True, "result": self._dispatch(name, args)}
        except InvestigationError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
        except (KeyError, TypeError) as exc:
            return {"ok": False, "error": {"code": "invalid_request", "message": f"bad arguments: {exc}"}}

    def _dispatch(self, name: str, args: dict[str, Any]) -> Any:
        s, p = self.service, self.principal
        if name == "investigation.ask":
            return s.ask(p, args["case_id"], args["question"], args["idempotency_key"])
        if name == "investigation.status":
            return s.get_job(args["job_id"])
        if name == "investigation.cancel":
            return s.cancel(p, args["job_id"])
        if name == "investigation.trace":
            return s.trace(args["job_id"])
        if name == "investigation.retrieve":
            return s.retrieve(p, args["case_id"], args["kind"], filters=args.get("filters"), text=args.get("text"), limit=args.get("limit", 10))
        if name == "investigation.replay":
            return s.replay(args["job_id"])
        return s.export_bundle(args["job_id"])
