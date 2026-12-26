import json
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import Mock

from osint_forge.ingestion.live_pipeline import LiveMapIngestionService
from osint_forge.ingestion.registry_inference import ExtractedSourceLink, infer_registry_proposals
from osint_forge.ingestion.source_registry import SourceRegistry, SourceRegistryError
from osint_forge.orchestrator.mission_store import MissionStore


FLAGS = ("auth_required", "enabled", "live_enabled_default", "live_capable", "operator_approval_required")


class SourceRegistryBooleanTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "config" / "source_registry.json"
        self.path.parent.mkdir()
        link = ExtractedSourceLink("Cloudmere rainfall", "https://rain.example/", "atlas", "https://atlas.example/")
        proposal, = infer_registry_proposals([link])
        self.entry = proposal.to_disabled_source_registry_entry(verified_at="2026-11-25")

    def save(self, entry):
        self.path.write_text(json.dumps({"sources": [entry]}), encoding="utf-8")

    def test_boolean_literals_round_trip_independently(self):
        for flag in FLAGS:
            for value in (False, True):
                with self.subTest(flag=flag, value=value):
                    entry = dict(self.entry, **{flag: value})
                    self.save(entry)
                    loaded = SourceRegistry.load(self.path).get(entry["source_id"])
                    for name in FLAGS:
                        self.assertIs(getattr(loaded, name), entry[name])

    def test_malformed_flags_are_rejected(self):
        for flag in FLAGS:
            for value in ("false", "true", "", 0, 1, 1.0, None, [], {}):
                with self.subTest(flag=flag, value=value):
                    self.save(dict(self.entry, **{flag: value}))
                    with self.assertRaisesRegex(SourceRegistryError, rf"\.{flag} must be a boolean"):
                        SourceRegistry.load(self.path)

    def test_missing_flags_are_rejected(self):
        for flag in FLAGS:
            with self.subTest(flag=flag):
                entry = self.entry.copy()
                del entry[flag]
                self.save(entry)
                with self.assertRaisesRegex(SourceRegistryError, f"missing fields: {flag}"):
                    SourceRegistry.load(self.path)

    def test_two_approval_settings_are_labels_and_never_open_the_live_gate(self):
        for approval in (False, True):
            for default in (False, True):
                with self.subTest(operator_approval_required=approval, live_enabled_default=default):
                    flags = {"enabled": True, "live_capable": True, "operator_approval_required": approval, "live_enabled_default": default}
                    self.save(dict(self.entry, **flags))
                    registry = SourceRegistry.load(self.path)
                    source_id = self.entry["source_id"]
                    with self.assertRaisesRegex(SourceRegistryError, "requires --live"):
                        registry.assert_live_allowed(source_id, explicit_live=False, confirm_live=True)
                    with self.assertRaisesRegex(SourceRegistryError, "requires --confirm-live"):
                        registry.assert_live_allowed(source_id, explicit_live=True, confirm_live=False)
                    entry = registry.assert_live_allowed(source_id, explicit_live=True, confirm_live=True)
                    self.assertEqual(entry.source_id, source_id)

    def test_service_initialization_propagates_invalid_default_registry(self):
        self.save(dict(self.entry, enabled="false"))
        with chdir(self.root), self.assertRaisesRegex(SourceRegistryError, "enabled must be a boolean"):
            LiveMapIngestionService(store=Mock(spec=MissionStore))

    def test_service_initialization_preserves_checked_in_declarations(self):
        service = LiveMapIngestionService(store=Mock(spec=MissionStore))
        declarations = json.loads(Path("config/source_registry.json").read_text(encoding="utf-8"))["sources"]
        self.assertEqual(set(service.registry.entries), {"gdelt", "reddit", "telegram", "usgs", "x"})
        for entry in declarations:
            self.assertEqual(service.registry.get(entry["source_id"]).to_dict(), entry)
