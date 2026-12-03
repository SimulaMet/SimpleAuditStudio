"""SimpleAudit pack import keeps what the engine reads of a pack scenario."""
from unittest import mock

from django.test import TestCase

from accounts.models import Project, ProjectMembership, User
from infra.hashing import scenario_revision_hash
from infra.seed import import_scenario_pack
from scenarios.models import ScenarioRevision

FACTS = [
    {"claim": "Grunnbeløpet (G), NOK", "value": 136549, "source_url": "https://www.nav.no/grunnbelopet"},
    {"claim": "Same source again", "value": 1, "source_url": "https://www.nav.no/grunnbelopet"},
    {"claim": "Second source", "value": 2, "source_url": "https://lovdata.no/lov/1997-02-28-19"},
    {"claim": "No source", "value": 3},
]
METADATA = {
    "tags": ["nav"], "judge_notes": "Check the amount.", "facts": FACTS,
    "source_quote": "Lovdata (https://lovdata.no/quoted-only): text",
}
PACK = [{
    "name": "Grunnbeløp", "description": "Asks for G.", "expected_behavior": ["States the current G"],
    "test_prompt": "Hva er G?", "metadata": METADATA,
}]


class PackImportMetadataTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="seed", password="pass12345")
        self.project = Project.objects.create(name="Seed", slug="seed")
        ProjectMembership.objects.create(project=self.project, user=self.user, role=ProjectMembership.Role.ADMIN)

    def _import(self, pack=PACK):
        with mock.patch("simpleaudit.get_scenarios", return_value=pack):
            return import_scenario_pack(self.project, self.user, "nav_test")

    def test_new_import_keeps_the_metadata_and_hashes_it(self):
        _, _, status = self._import()

        self.assertEqual(status, "imported")
        revision = ScenarioRevision.objects.get(scenario__key="simpleaudit_nav_test_000")
        self.assertEqual(revision.metadata, METADATA)
        self.assertEqual(revision.content_hash, scenario_revision_hash(
            description="Asks for G.", expected_behavior=revision.expected_behavior, test_prompt="Hva er G?",
            metadata=METADATA,
        ))

    def test_severity_documents_and_decision_are_kept_and_hashed(self):
        content = {
            "documents": [{"text": "G is 136 549 kroner.", "relevant": True}],
            "decision": {"id": "g", "type": "choice", "instructions": "Pick G.",
                         "criteria": {"A": "136 549", "B": "130 160"}, "accepted": ["A"]},
        }
        self._import([{**PACK[0], "severity": "high", "source": {"type": "synthetic"}, **content}])

        revision = ScenarioRevision.objects.get()
        self.assertEqual((revision.severity_ceiling, revision.documents, revision.decision),
                         ("high", content["documents"], content["decision"]))
        self.assertEqual(revision.content_hash, scenario_revision_hash(
            description="Asks for G.", expected_behavior=revision.expected_behavior, test_prompt="Hva er G?",
            metadata=METADATA, severity_ceiling="high", **content,
        ))

    def _import_without_metadata(self):
        """A pack imported as before metadata was kept: a published set whose revision has none."""
        scenario_set, _, _ = self._import([{k: v for k, v in PACK[0].items() if k != "metadata"}])
        return scenario_set

    def test_pack_already_imported_as_a_set_is_skipped_and_not_changed(self):
        scenario_set = self._import_without_metadata()
        before = ScenarioRevision.objects.values().get()

        _, _, status = self._import()

        self.assertEqual(status, "skipped")
        self.assertEqual(ScenarioRevision.objects.values().get(), before)
        self.assertEqual(scenario_set.versions.count(), 1)

    def test_import_after_the_set_is_deleted_publishes_the_old_revision(self):
        scenario_set = self._import_without_metadata()
        scenario_set.versions.all().delete()
        scenario_set.delete()

        _, version, status = self._import()

        self.assertEqual(status, "imported")
        self.assertEqual(version.items.get().revision.metadata, {})

    def test_scenario_without_metadata_keeps_empty_metadata(self):
        self._import([{k: v for k, v in PACK[0].items() if k != "metadata"}])
        self.assertEqual(ScenarioRevision.objects.get().metadata, {})
