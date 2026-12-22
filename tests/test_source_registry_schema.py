from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from osint_forge.ingestion.check_registry import check_registry, main
from osint_forge.ingestion.registry_inference import ExtractedSourceLink, infer_registry_proposals
from osint_forge.ingestion.source_registry import SourceRegistry, SourceRegistryError


CONFIG = Path(__file__).resolve().parents[1] / "config" / "source_registry.json"


def weather_proposal():
    link = ExtractedSourceLink(
        title="Cloudmere public rainfall map",
        url="https://cloudmere.example/api/rainfall",
        hub_id="cloudmere_atlas",
        hub_url="https://atlas.example/",
    )
    proposal, = infer_registry_proposals([link])
    return proposal.to_disabled_source_registry_entry(verified_at="2026-11-25")


def report(path):
    output = io.StringIO()
    with redirect_stdout(output):
        code = main([str(path)])
    return code, json.loads(output.getvalue())


class RegistryCheckTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "registry.json"

    def save(self, payload):
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def assert_review(self, field):
        code, result = report(self.path)
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "review_required")
        self.assertIn(field, result["error"])
        self.assertNotIn("sources", result)

    def test_checked_in_registry_matches_loader_and_declared_source_flags(self):
        self.assertEqual(check_registry(CONFIG).list_sources(), SourceRegistry.load(CONFIG).list_sources())
        code, result = report(CONFIG)
        self.assertEqual((code, result["status"]), (0, "valid"))
        by_id = {row["source_id"]: row for row in result["sources"]}
        for source_id in ("gdelt", "usgs", "reddit", "telegram", "x"):
            row = by_id[source_id]
            self.assertEqual(row["enabled"], source_id in {"gdelt", "usgs"})
            self.assertEqual(row["live_capable"], source_id in {"gdelt", "usgs"})
            self.assertIs(row["live_enabled_default"], False)
            self.assertIs(row["operator_approval_required"], True)

    def test_generated_proposal_preserves_disabled_status_and_extension_fields_on_disk(self):
        entry = weather_proposal()
        entry["map_edition"] = 3
        self.save({"edition": "winter", "sources": [entry]})
        before = self.path.read_bytes()
        loaded = check_registry(self.path).get(entry["source_id"])
        self.assertEqual(loaded.adapter, "ManualRegistryReviewAdapter")
        self.assertEqual(loaded.collection_mode, "disabled")
        self.assertFalse(loaded.enabled)
        self.assertFalse(loaded.live_capable)
        self.assertFalse(loaded.live_enabled_default)
        self.assertTrue(loaded.operator_approval_required)
        self.assertEqual(self.path.read_bytes(), before)

    def test_string_false_is_rejected_by_loader_and_checker(self):
        entry = weather_proposal()
        entry["enabled"] = "false"
        self.save({"sources": [entry]})
        with self.assertRaises(SourceRegistryError):
            SourceRegistry.load(self.path)
        self.assert_review("$.sources[0].enabled must be a boolean")

    def test_missing_fields_require_review_including_dataclass_defaults(self):
        entry = weather_proposal()
        for field in entry:
            with self.subTest(field=field):
                legacy = entry.copy()
                del legacy[field]
                self.save({"sources": [legacy]})
                self.assert_review(f"$.sources[0].{field} is required")

    def test_wrong_types_blank_text_and_unknown_risk_require_review(self):
        for field, value in (
            ("legal_basis", None), ("notes", 4), ("auth_required", 1),
            ("live_capable", "true"), ("operator_approval_required", None),
            ("live_enabled_default", 0), ("pii_policy", " \t"), ("pii_risk", "unknown"),
        ):
            with self.subTest(field=field):
                self.save({"sources": [dict(weather_proposal(), **{field: value})]})
                self.assert_review(field)

    def test_source_ids_are_unique_even_when_entries_differ(self):
        entry = weather_proposal()
        self.save({"sources": [entry, dict(entry, display_name="Cloudmere winter rainfall map")]})
        self.assert_review("duplicate source_id")

    def test_empty_list_allowed_but_missing_or_malformed_container_requires_review(self):
        self.save({"sources": []})
        self.assertEqual(report(self.path), (0, {"status": "valid", "sources": []}))
        for payload, message in (({}, "$.sources"), ([], "$ must be an object"),
                                 ({"sources": {}}, "$.sources"), ({"sources": [[]]}, "$.sources[0]")):
            with self.subTest(payload=payload):
                self.save(payload)
                self.assert_review(message)

    def test_ambiguous_or_non_json_input_requires_review(self):
        for raw, message in (
            ('{"sources": [], "sources": []}', "duplicate JSON member"),
            ('{"sources": [], "rainfall": NaN}', "invalid JSON constant"),
            ('{"sources":', "Expecting value"),
        ):
            with self.subTest(raw=raw):
                self.path.write_text(raw, encoding="utf-8")
                self.assert_review(message)
