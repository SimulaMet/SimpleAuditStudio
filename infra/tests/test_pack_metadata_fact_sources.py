"""The source URLs of a scenario's dated facts are shown as links."""
from django.test import Client, TestCase

from accounts.models import Project, ProjectMembership, User
from audits.events import ScenarioResult
from audits.models import Experiment
from infra.source_chips import fact_source_chips
from infra.tests.factories import AuditRunFactory
from scenarios.models import ScenarioSet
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


class FactSourceChipsTests(TestCase):
    def test_each_fact_source_once_in_order_and_no_free_text(self):
        chips = fact_source_chips(METADATA)
        self.assertEqual([c["full"] for c in chips], ["https://www.nav.no/grunnbelopet", "https://lovdata.no/lov/1997-02-28-19"])
        self.assertTrue(all(c["href"] for c in chips))

    def test_the_same_address_with_and_without_a_trailing_slash_shows_once(self):
        chips = fact_source_chips({"facts": [{"source_url": "https://a.no/x"}, {"source_url": "https://a.no/x/"}]})
        self.assertEqual([c["full"] for c in chips], ["https://a.no/x"])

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
            result={"severity": "pass", "summary": "ok", "conversation": [{"role": "user", "content": "G?"}],
                    "judgment": {"scenario_metadata": {"facts": FACTS}}},
        )
        url = f"/runs/{run.id}/results/{result.id}/"

        self._assert_fact_links(self.client.get(url))
        anonymous = Client().get(url)
        self.assertEqual(anonymous.status_code, 200)
        # The links are for members; the raw result a public page shows holds
        # the facts the engine copied into it, addresses included.
        self.assertNotContains(anonymous, 'href="https://www.nav.no/grunnbelopet"')
        self.assertContains(anonymous, "nav.no/grunnbelopet")
        self.assertNotContains(anonymous, 'data-testid="fact-sources"')
