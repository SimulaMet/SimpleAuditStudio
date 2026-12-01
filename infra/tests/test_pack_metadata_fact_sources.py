"""SimpleAudit pack import keeps the pack's metadata; fact source URLs are shown as links."""
from unittest import mock

from django.test import Client, TestCase

from accounts.models import Project, ProjectMembership, User
from audits.events import ScenarioResult
from audits.models import Experiment
from infra.hashing import scenario_revision_hash
from infra.seed import import_scenario_pack
from infra.source_chips import fact_source_chips
from infra.tests.factories import AuditRunFactory
from scenarios.models import Scenario, ScenarioRevision, ScenarioSet
from scenarios.services import create_scenario, publish_scenario_set_version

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

    def test_existing_revision_is_left_as_it_is(self):
        scenario = Scenario.objects.create(project=self.project, key="simpleaudit_nav_test_000", title="Grunnbeløp")
        old_hash = scenario_revision_hash(
            description="Asks for G.", expected_behavior=[], test_prompt="Hva er G?", metadata={},
        )
        ScenarioRevision.objects.create(
            scenario=scenario, revision=1, description="Asks for G.", expected_behavior=[], test_prompt="Hva er G?",
            metadata={}, content_hash=old_hash, created_by=self.user,
        )

        self._import()

        revision = ScenarioRevision.objects.get(scenario=scenario)
        self.assertEqual((revision.metadata, revision.content_hash), ({}, old_hash))
        self.assertEqual(scenario.revisions.count(), 1)

    def test_scenario_without_metadata_keeps_empty_metadata(self):
        self._import([{k: v for k, v in PACK[0].items() if k != "metadata"}])
        self.assertEqual(ScenarioRevision.objects.get().metadata, {})


class FactSourceChipsTests(TestCase):
    def test_each_fact_source_once_in_order_and_no_free_text(self):
        chips = fact_source_chips(METADATA)
        self.assertEqual([c["full"] for c in chips], ["https://www.nav.no/grunnbelopet", "https://lovdata.no/lov/1997-02-28-19"])
        self.assertTrue(all(c["href"] for c in chips))

    def test_unusable_facts_give_nothing(self):
        for metadata in (None, {}, {"facts": "https://x.no"}, {"facts": [{"source_url": 5}, "https://x.no"]}):
            self.assertEqual(fact_source_chips(metadata), [])

    def test_unsafe_source_is_text_not_a_link(self):
        (chip,) = fact_source_chips({"facts": [{"source_url": "javascript:alert(1)"}]})
        self.assertIsNone(chip["href"])


class FactSourcePagesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="facts", password="pass12345")
        self.project = Project.objects.create(name="Facts", slug="facts")
        ProjectMembership.objects.create(project=self.project, user=self.user, role=ProjectMembership.Role.AUDITOR)
        self.sset = ScenarioSet.objects.create(project=self.project, name="Set")
        scenario = create_scenario(
            project=self.project, user=self.user, key="g", title="Grunnbeløp", description="Asks for G.",
            expected_behavior=["States the current G"], metadata=METADATA,
        )
        self.version = publish_scenario_set_version(scenario_set=self.sset, user=self.user, scenario_ids=[scenario.id])
        self.client.force_login(self.user)
        session = self.client.session
        session["active_project_id"] = self.project.id
        session.save()

    def _assert_fact_links(self, response):
        self.assertContains(response, 'data-testid="fact-sources"')
        self.assertContains(response, '<a href="https://www.nav.no/grunnbelopet" target="_blank" rel="noopener noreferrer"', count=1)
        self.assertContains(response, '<a href="https://lovdata.no/lov/1997-02-28-19" target="_blank"')
        # The URL inside the free-text source quote is not turned into a link.
        self.assertNotContains(response, 'href="https://lovdata.no/quoted-only"')

    def test_scenarios_page_links_the_fact_sources(self):
        self._assert_fact_links(self.client.get(f"/scenarios/?set={self.sset.id}"))

    def test_result_page_links_the_fact_sources_for_members_only(self):
        public = Experiment.objects.create(project=self.project, name="Public", visibility=Experiment.Visibility.PUBLIC)
        run = AuditRunFactory(project=self.project, scenario_set_version=self.version, experiment=public)
        result = ScenarioResult.objects.create(
            run_id=run.id, version_item_id=str(self.version.items.get().id), status="completed",
            result={"severity": "pass", "summary": "ok", "conversation": [{"role": "user", "content": "G?"}]},
        )
        url = f"/runs/{run.id}/results/{result.id}/"

        self._assert_fact_links(self.client.get(url))
        anonymous = Client().get(url)
        self.assertEqual(anonymous.status_code, 200)
        self.assertNotContains(anonymous, "nav.no/grunnbelopet")
        self.assertNotContains(anonymous, 'data-testid="fact-sources"')
