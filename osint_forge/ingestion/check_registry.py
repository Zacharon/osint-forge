"""Check the shape of a saved source registry offline. Opens no source URL."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from runner.schema_tools import validate_payload_against_schema

from .source_registry import SourceRegistry, SourceRegistryEntry, SourceRegistryError


SCHEMA_ROOT = Path(__file__).resolve().parents[2] / "schemas"


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members = {}
    for key, value in pairs:
        if key in members:
            raise ValueError(f"duplicate JSON member {key!r}")
        members[key] = value
    return members


def _reject_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant {token}")


def check_registry(path: Path) -> SourceRegistry:
    """Read once so the checked types and registry describe the same bytes."""
    payload = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_unique_members,
        parse_constant=_reject_constant,
    )
    validate_payload_against_schema(SCHEMA_ROOT, "source_registry.schema.json", payload)

    # The runner's schema subset checks types and the risk enum. The loader's
    # own entry validation enforces nonblank text; the registry enforces unique IDs.
    entries = []
    for index, item in enumerate(payload["sources"]):
        try:
            entries.append(SourceRegistryEntry.from_dict(item))
        except SourceRegistryError as exc:
            raise SourceRegistryError(f"$.sources[{index}]: {exc}") from exc
    return SourceRegistry(entries)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path, nargs="?", default=Path("config/source_registry.json"))
    args = parser.parse_args(argv)
    try:
        registry = check_registry(args.registry)
    except (OSError, ValueError, SourceRegistryError) as exc:
        print(json.dumps({"status": "review_required", "error": str(exc)}))
        return 1

    sources = [
        {
            "source_id": entry["source_id"],
            "enabled": entry["enabled"],
            "live_capable": entry["live_capable"],
            "live_enabled_default": entry["live_enabled_default"],
            "operator_approval_required": entry["operator_approval_required"],
        }
        for entry in registry.list_sources()
    ]
    print(json.dumps({"status": "valid", "sources": sources}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
