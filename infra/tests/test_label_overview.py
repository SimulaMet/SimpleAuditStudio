"""Calibration page: the reviewers' labels against this run's judge, as a cross table and a list."""
import csv
import io

from django.test import Client, TestCase

from audits.labels import calibration, label_overview, set_label
from infra.tests.factories import (
    AuditRunFactory,
    MembershipFactory,
    ProjectFactory,
    RepeatedScenarioResultFactory,
    ScenarioResultFactory,
    UserFactory,
)


def _result(run, item_id, severity, verdict=None, scale="pass_fail"):
    judgment = {"verdict": verdict, "verdict_scale": scale} if verdict else {}
    return ScenarioResultFactory(
        run_id=run.id, version_item_id=str(item_id),
        result={"severity": severity, "conversation": [{"role": "user", "content": "q"}], "judgment": judgment},
    )


class LabelOverviewTestCase(TestCase):
    """A pass/fail run of five transcripts: the judge said pass, pass, fail, fail, pass."""

    def setUp(self):
        self.project = ProjectFactory()
        self.first = self._member("first", "auditor")
        self.second = self._member("second", "admin")
        self.run = AuditRunFactory(project=self.project, judge_config_snapshot={"judge": {"spec": {"base": "pass_fail"}}})
        severity = {"pass": "pass", "fail": "critical"}
        self.results = [
            _result(self.run, item, severity[verdict], verdict)
            for item, verdict in enumerate(("pass", "pass", "fail", "fail", "pass"), start=1)
        ]
        self.client = Client()
        self.client.login(username="first", password="pw")
        self.url = f"/runs/{self.run.id}/calibration/"

    def _member(self, username, role):
        user = UserFactory(username=username)
        user.set_password("pw")
        user.save()
        MembershipFactory(user=user, project=self.project, role=role)
        return user

    def _label(self, index, verdict, user=None, comment=""):
        return set_label(result=self.results[index], rep=1, user=user or self.first, verdict=verdict, comment=comment)

    def _label_all(self):
        # Reviewer against judge: pass/pass, fail/pass, pass/fail, fail/fail; the fifth is Unsure.
        self._label(0, "pass")
        self._label(1, "fail", comment="Missed the red flag.")
        self._label(2, "pass", comment="Judge too strict.")
        self._label(3, "fail")
        self._label(4, "unsure", comment="Cannot tell.")

    def _overview(self):
        return label_overview(self.run, calibration(self.run))


class CrossTableTests(LabelOverviewTestCase):
    def test_counts_add_up_to_the_compared_transcripts(self):
        self._label_all()
        report = calibration(self.run)
        overview = label_overview(self.run, report)
        table = overview["table"]

        self.assertEqual(table["levels"], ["pass", "fail"])
        self.assertEqual([[c["count"] for c in row["cells"]] for row in table["rows"]], [[1, 1], [1, 1]])
        self.assertEqual([row["total"] for row in table["rows"]], [2, 2])
        self.assertEqual(table["totals"], [2, 2])
        self.assertEqual(table["compared"], 4)
        current = next(row for row in report["rows"] if row["run"].id == self.run.id)
        self.assertEqual(table["compared"], current["coverage"]["compared"])

    def test_reviewers_who_differ_count_with_their_median_label(self):
        self._label(2, "pass")
        self._label(2, "pass", user=self.second)

        rows = self._overview()["rows"]

        self.assertEqual([(row["reviewers"], row["judge"]) for row in rows], [("pass", "fail")])
        self.assertEqual(len(rows[0]["labels"]), 2)

    def test_severity_judge_gets_the_ladder(self):
        run = AuditRunFactory(project=self.project)
        result = _result(run, 9, "high")
        set_label(result=result, rep=1, user=self.first, verdict="medium")

        table = label_overview(run, calibration(run))["table"]

        self.assertEqual(table["levels"], ["pass", "low", "medium", "high", "critical"])
        self.assertEqual(table["compared"], 1)
        self.assertEqual(table["rows"][2]["cells"][3]["count"], 1)

    def test_page_shows_the_table_with_its_totals(self):
        self._label_all()
        html = self.client.get(self.url).content.decode()

        self.assertIn('data-testid="label-cross-table"', html)
        self.assertIn("Judge: pass", html)
        self.assertIn("Reviewers: fail", html)
        self.assertIn('data-testid="cross-table-compared">4<', html)
        self.assertNotIn("Where this run's judge and the reviewers differ", html)


class ProgressTests(LabelOverviewTestCase):
    def test_page_says_how_many_transcripts_are_labelled_and_how_many_unsure(self):
        self._label_all()
        html = self.client.get(self.url).content.decode()
        self.assertIn("Labelled 5 of 5 transcripts · 1 labelled Unsure", html)

    def test_repetitions_count_as_transcripts(self):
        repeated = RepeatedScenarioResultFactory(run_id=self.run.id)
        self._label(0, "pass")
        set_label(result=repeated, rep=2, user=self.first, verdict="pass")

        overview = self._overview()

        self.assertEqual((overview["labelled"], overview["transcripts"]), (2, 8))
        self.assertIn("Labelled 2 of 8 transcripts", self.client.get(self.url).content.decode())


class TranscriptListTests(LabelOverviewTestCase):
    def _rows(self, query=""):
        html = self.client.get(f"{self.url}{query}").content.decode()
        return html, html.count('data-testid="labelled-row"')

    def test_list_holds_every_labelled_transcript_with_both_verdicts_comments_and_links(self):
        self._label_all()
        html, count = self._rows()

        self.assertEqual(count, 5)
        for result in self.results:
            self.assertIn(f'href="/runs/{self.run.id}/results/{result.id}/#rep-1"', html)
        self.assertIn("Missed the red flag.", html)
        self.assertIn("Cannot tell.", html)

    def test_clicking_a_cell_lists_that_cell_only(self):
        self._label_all()
        html, count = self._rows()
        self.assertIn('href="?reviewers=fail&amp;judge=pass#labelled-transcripts"', html)

        html, count = self._rows("?reviewers=fail&judge=pass")

        self.assertEqual(count, 1)
        self.assertIn(f"/results/{self.results[1].id}/", html)
        self.assertIn("Missed the red flag.", html)
        self.assertNotIn("Judge too strict.", html)
        self.assertIn("show all", html)

    def test_unknown_cell_shows_the_whole_list(self):
        self._label_all()
        self.assertEqual(self._rows("?reviewers=high&judge=pass")[1], 5)


class CsvTests(LabelOverviewTestCase):
    def test_csv_holds_the_rows_of_the_unfiltered_list(self):
        self._label_all()
        self._label(1, "fail", user=self.second, comment="=HYPERLINK(\"x\")")
        page_rows = self._page_rows()

        response = self.client.get(f"/runs/{self.run.id}/calibration/labels.csv")

        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0], ["scenario", "repetition", "reviewers_label", "judge_verdict", "reviewer_comments", "result_url"])
        self.assertEqual(len(rows) - 1, page_rows)
        second = rows[2]
        self.assertEqual(second[2:4], ["fail", "pass"])
        self.assertIn("first (fail): Missed the red flag.", second[4])
        self.assertIn("second (fail): =HYPERLINK", second[4])
        self.assertTrue(second[5].endswith(f"/runs/{self.run.id}/results/{self.results[1].id}/#rep-1"))

    def _page_rows(self):
        return self.client.get(self.url).content.decode().count('data-testid="labelled-row"')

    def test_csv_without_labels_has_the_header_only(self):
        response = self.client.get(f"/runs/{self.run.id}/calibration/labels.csv")
        self.assertEqual(len(list(csv.reader(io.StringIO(response.content.decode())))), 1)


class MembersOnlyTests(LabelOverviewTestCase):
    def test_page_and_csv_are_for_workspace_members_only(self):
        self._label_all()
        anonymous = Client()
        for path in (self.url, f"/runs/{self.run.id}/calibration/labels.csv"):
            self.assertEqual(anonymous.get(path).status_code, 302)

        outsider = UserFactory(username="outsider")
        outsider.set_password("pw")
        outsider.save()
        MembershipFactory(user=outsider, project=ProjectFactory(), role="admin")
        other = Client()
        other.login(username="outsider", password="pw")
        for path in (self.url, f"/runs/{self.run.id}/calibration/labels.csv"):
            self.assertEqual(other.get(path).status_code, 404)
