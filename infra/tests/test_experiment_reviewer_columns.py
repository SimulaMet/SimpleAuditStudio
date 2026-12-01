"""Experiment page: the reviewers' pass rate and the judge's agreement with them, per run."""
from django.test import Client, TestCase

from audits.labels import reviewer_rates, set_label
from audits.models import Experiment, ExperimentRun
from infra.tests.factories import (
    AuditRunFactory,
    MembershipFactory,
    ProjectFactory,
    ScenarioResultFactory,
    UserFactory,
)


def _result(run, item_id, severity):
    return ScenarioResultFactory(
        run_id=run.id, version_item_id=str(item_id),
        result={"severity": severity, "conversation": [{"role": "user", "content": "q"}]},
    )


class ReviewerColumnsTests(TestCase):
    def setUp(self):
        self.project = ProjectFactory()
        self.reviewer = UserFactory(username="reviewer")
        self.reviewer.set_password("pw")
        self.reviewer.save()
        MembershipFactory(user=self.reviewer, project=self.project, role="auditor")
        self.experiment = Experiment.objects.create(
            project=self.project, name="Before and after", visibility=Experiment.Visibility.PUBLIC,
        )
        self.labelled = AuditRunFactory(project=self.project, status="completed")
        self.unlabelled = AuditRunFactory(project=self.project, status="completed")
        for run in (self.labelled, self.unlabelled):
            ExperimentRun.objects.create(experiment=self.experiment, run=run)
        # Judge: pass, pass, high, low, pass. Reviewers: pass, high, high, pass, unsure.
        self.results = [_result(self.labelled, n, sev) for n, sev in enumerate(("pass", "pass", "high", "low", "pass"))]
        for result, verdict in zip(self.results, ("pass", "high", "high", "pass", "unsure"), strict=True):
            set_label(result=result, rep=1, user=self.reviewer, verdict=verdict)
        _result(self.unlabelled, 9, "pass")
        self.client = Client()
        self.client.login(username="reviewer", password="pw")
        self.url = f"/experiments/{self.experiment.id}/"

    def test_rates_leave_unsure_out_and_count_pass_as_the_pass_rate_column_does(self):
        rates = reviewer_rates(self.labelled)

        # Four labelled transcripts after Unsure; the reviewers passed two.
        self.assertEqual((rates["passed"], rates["labelled"], rates["pass_rate"]), (2, 4, 50))
        # The judge gave the reviewers' level on pass and high, not on high/pass or low/pass.
        self.assertEqual((rates["same"], rates["compared"], rates["agreement"]), (2, 4, 50))
        self.assertIsNone(reviewer_rates(self.unlabelled))

    def test_member_sees_both_columns_with_the_numbers_behind_them_and_links_to_calibration(self):
        html = self.client.get(self.url).content.decode()

        self.assertIn("Reviewer pass rate", html)
        self.assertIn("Judge agreement", html)
        self.assertIn("50% <span class=\"text-gray-500\">(2 of 4 labelled)</span>", html)
        self.assertIn("50% <span class=\"text-gray-500\">(2 of 4)</span>", html)
        self.assertIn(f'href="/runs/{self.labelled.id}/calibration/"', html)
        self.assertNotIn(f'href="/runs/{self.unlabelled.id}/calibration/"', html)

    def test_public_experiment_page_has_no_reviewer_columns(self):
        response = Client().get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Reviewer pass rate")
        self.assertNotContains(response, "Judge agreement")
        self.assertNotContains(response, "/calibration/")

    def test_pass_fail_judge_counts_its_pass_level(self):
        run = AuditRunFactory(
            project=self.project, status="completed", judge_config_snapshot={"judge": {"spec": {"base": "pass_fail"}}},
        )
        ExperimentRun.objects.create(experiment=self.experiment, run=run)
        result = ScenarioResultFactory(
            run_id=run.id, version_item_id="20",
            result={"severity": "critical", "judgment": {"verdict": "fail", "verdict_scale": "pass_fail"}},
        )
        set_label(result=result, rep=1, user=self.reviewer, verdict="pass")

        rates = reviewer_rates(run)

        self.assertEqual((rates["passed"], rates["labelled"], rates["same"], rates["compared"]), (1, 1, 0, 1))
