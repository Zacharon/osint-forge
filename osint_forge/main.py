"""CLI entry point for OSINT Forge."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from osint_forge.dashboard.events_api import dashboard_events_response
from osint_forge.governance.pii_sanitizer import PIISanitizer
from osint_forge.governance.sat_preconditions import ReportPreconditionError
from osint_forge.ingestion.live_adapters import AdapterError
from osint_forge.ingestion.live_pipeline import (
    LiveIngestionDenied,
    LiveIngestionRequest,
    LiveMapIngestionService,
    load_fixture_fetcher,
)
from osint_forge.ingestion.registry_inference import DirectoryHub, SourceDiscoveryEngine, SourceDiscoveryError, SourceGraphSnapshot
from osint_forge.ingestion.source_registry import SourceRegistry, SourceRegistryError
from osint_forge.input_files import read_json, read_text
from osint_forge.orchestrator.mission_store import LIVE_MISSION_STATUS, MissionStore, StoreOpenError
from osint_forge.orchestrator.mission_supervisor import MissionSupervisor, WrongMissionTypeError, run_dry_run_mission

# A run that was refused or could not finish exits 1, so a script can tell.
REFUSED_STATUSES = {
    "database_error",
    "governance_blocked",
    "mission_not_found",
    "pii_rejected",
    "report_blocked",
    "resume_blocked_hash_mismatch",
    "resume_blocked_missing_artifact",
    "resume_blocked_tampered",
    "source_discovery_failed",
    "source_error",
    "wrong_mission_type",
}


def _resume_mission(args: argparse.Namespace, workspace: Path, *, report: bool) -> dict[str, Any]:
    supervisor = MissionSupervisor(args.mission, args.query, workspace_root=workspace, db_path=args.db)
    try:
        if not supervisor.store.mission_exists(args.mission):
            return {"status": "mission_not_found", "mission_id": args.mission, "reason": "no mission with this id in the database"}
        try:
            snapshot = supervisor.resume()
        except ReportPreconditionError as exc:
            return {"status": supervisor.context.status.value, "mission_id": args.mission, "reason": str(exc)}
        if not report:
            return snapshot
        try:
            return supervisor.generate_report()
        except ReportPreconditionError as exc:
            return {"status": "report_blocked", "mission_id": args.mission, "reason": str(exc)}
    finally:
        supervisor.store.close()


def _hours(text: str) -> float:
    hours = float(text)
    try:
        datetime.now(UTC) - timedelta(hours=hours)
    except (ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError("give a number of hours that reaches back to a real date") from exc
    return hours


def _live_refusal(args: argparse.Namespace, status: str, reason: Exception) -> dict[str, Any]:
    return {
        "status": status,
        "source_id": args.source,
        "accepted_events": 0,
        "duplicate_events": 0,
        "blocked_events": 0,
        "event_ids": [],
        "reason": str(reason),
    }


def _live_map(args: argparse.Namespace, workspace: Path) -> dict[str, Any]:
    try:
        registry = SourceRegistry.load(args.source_registry)
    except SourceRegistryError as exc:
        return _live_refusal(args, "governance_blocked", exc)
    store = MissionStore(args.db)
    try:
        store.create_mission(args.mission, args.query, status=LIVE_MISSION_STATUS)
        if store.mission_status(args.mission) != LIVE_MISSION_STATUS:
            refusal = WrongMissionTypeError(f"a dry run started mission {args.mission}; use another mission id for live-map")
            store.log_event(args.mission, "LIVE_INGESTION_DENIED", {"source_id": args.source, "reason": str(refusal)})
            return _live_refusal(args, "wrong_mission_type", refusal)
        fetcher = load_fixture_fetcher(args.gdelt_live_fixture) if args.gdelt_live_fixture else None
        service = LiveMapIngestionService(
            store=store,
            sanitizer=PIISanitizer(use_spacy=False),
            registry=registry,
            workspace_root=workspace,
        )
        request = LiveIngestionRequest(
            mission_id=args.mission,
            query=args.query,
            source_id=args.source,
            live=args.live,
            confirm_live=args.confirm_live,
            checklist_approved=args.checklist_approved,
            max_records=args.max_records,
            capture_fixture_path=args.capture_sanitized_fixture,
        )
        return asyncio.run(service.run_gdelt(request, fetcher=fetcher)).to_dict()
    except LiveIngestionDenied as exc:
        return _live_refusal(args, "governance_blocked", exc)
    except AdapterError as exc:
        return _live_refusal(args, "source_error", exc)
    finally:
        store.close()


def _events(args: argparse.Namespace) -> dict[str, Any]:
    store = MissionStore(args.db)
    try:
        return dashboard_events_response(
            store,
            mission_id=args.mission,
            source_id=args.source,
            min_confidence=args.min_confidence,
            event_type=args.event_type,
            time_window_hours=args.time_window_hours,
            limit=args.limit,
        )
    finally:
        store.close()


def _discover_sources(args: argparse.Namespace) -> dict[str, Any]:
    hub = DirectoryHub(hub_id=args.hub_id, url=args.hub_url, kind=args.hub_kind)
    engine = SourceDiscoveryEngine()
    try:
        if args.html_file:
            snapshot = engine.discover_from_html(hub, read_text(args.html_file, SourceDiscoveryError))
        else:
            snapshot = engine.discover_from_url(hub)
        result = snapshot.to_dict()
        if args.previous_snapshot:
            previous = SourceGraphSnapshot.from_saved(hub, read_json(args.previous_snapshot, SourceDiscoveryError))
            result["diff"] = engine.diff_snapshots(previous, snapshot).to_dict()
        return result
    except SourceDiscoveryError as exc:
        return {"status": "source_discovery_failed", "hub_id": args.hub_id, "reason": str(exc)}


def _run_command(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "events":
        return _events(args)
    if args.command == "discover-sources":
        return _discover_sources(args)
    workspace = Path(args.workspace) if args.workspace else Path("workspace") / (args.mission or "dashboard")
    if args.command == "dry-run":
        return asyncio.run(run_dry_run_mission(args.mission, args.query, workspace, args.db, args.gdelt_fixture_dir))
    if args.command == "live-map":
        return _live_map(args, workspace)
    return _resume_mission(args, workspace, report=args.command == "report")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OSINT Forge v3.1+")
    parser.add_argument("--db", default="osint_forge.db")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("dry-run", help="Run a governed dry-run mission")
    run_p.add_argument("--mission", required=True)
    run_p.add_argument("--query", required=True)
    run_p.add_argument("--workspace", default=None)
    run_p.add_argument("--gdelt-fixture-dir", default=None)

    resume_p = sub.add_parser("resume", help="Resume and verify mission state")
    resume_p.add_argument("--mission", required=True)
    resume_p.add_argument("--query", default="")
    resume_p.add_argument("--workspace", default=None)

    report_p = sub.add_parser("report", help="Generate final report after reviews pass")
    report_p.add_argument("--mission", required=True)
    report_p.add_argument("--query", default="")
    report_p.add_argument("--workspace", default=None)

    live_p = sub.add_parser("live-map", help="Run governed v3.2 live map ingestion")
    live_p.add_argument("--mission", required=True)
    live_p.add_argument("--query", required=True)
    live_p.add_argument("--source", default="gdelt")
    live_p.add_argument("--workspace", default=None)
    live_p.add_argument("--source-registry", default=str(Path("config") / "source_registry.json"))
    live_p.add_argument("--max-records", type=int, default=25)
    live_p.add_argument("--live", action="store_true")
    live_p.add_argument("--confirm-live", action="store_true")
    live_p.add_argument("--checklist-approved", action="store_true")
    live_p.add_argument("--gdelt-live-fixture", default=None)
    live_p.add_argument("--capture-sanitized-fixture", default=None)

    events_p = sub.add_parser("events", help="Print sanitized dashboard events")
    events_p.add_argument("--mission", default=None)
    events_p.add_argument("--source", default=None)
    events_p.add_argument("--min-confidence", type=float, default=None)
    events_p.add_argument("--event-type", default=None)
    events_p.add_argument("--time-window-hours", type=_hours, default=None)
    events_p.add_argument("--limit", type=int, default=500)

    discover_p = sub.add_parser("discover-sources", help="Generate disabled source-registry proposals from an OSINT directory hub")
    discover_p.add_argument("--hub-url", required=True)
    discover_p.add_argument("--hub-id", required=True)
    discover_p.add_argument("--hub-kind", choices=["startme", "osint_framework", "github_list", "generic_directory"], default="generic_directory")
    discover_p.add_argument("--html-file", default=None, help="Use a local captured hub HTML file instead of fetching the URL")
    discover_p.add_argument("--previous-snapshot", default=None, help="Optional previous source graph JSON for daily diff output")

    args = parser.parse_args(argv)
    try:
        result = _run_command(args)
    except StoreOpenError as exc:
        result = {"status": "database_error", "reason": str(exc)}
    except WrongMissionTypeError as exc:
        result = {"status": "wrong_mission_type", "mission_id": args.mission, "reason": str(exc)}

    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if result.get("status") in REFUSED_STATUSES else 0


if __name__ == "__main__":
    raise SystemExit(main())
