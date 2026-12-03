"""The run page during blind review, and the workspace setting that opens results blind."""
from audits.labels import set_label
from infra.tests.test_review_mode import ReviewTestCase


class RunPageTests(ReviewTestCase):
    def _run_page(self):
        return self.client.get(f"/runs/{self.run.id}/")

    def _rows(self):
        return {row["result_id"]: row for row in self._run_page().context["results"]}

    def test_verdicts_show_before_blind_review_is_started(self):
        self.assertEqual(self._rows()[self.single.id]["severity"], "high")
        self.assertNotContains(self._run_page(), 'data-testid="verdict-hidden"')

    def test_started_review_hides_each_scenario_until_it_is_labelled(self):
        self.client.get(f"/runs/{self.run.id}/review/")
        page = self._run_page()
        self.assertContains(page, 'data-testid="verdict-hidden"', count=2)
        self.assertNotContains(page, ">high</span>")
        self.assertNotContains(page, "Judge summary.")

        self._click(self.single, "pass")
        rows = self._rows()
        self.assertEqual(rows[self.single.id]["severity"], "high")
        self.assertEqual(rows[self.repeated.id]["severity"], "")

        for rep in (1, 2, 3):
            self._click(self.repeated, "pass", rep=rep)
        self.assertNotContains(self._run_page(), 'data-testid="verdict-hidden"')

    def test_refreshed_results_list_hides_them_too(self):
        self.client.get(self._review(self.single))
        fragment = self.client.get(f"/runs/{self.run.id}/results-fragment/")
        self.assertContains(fragment, 'data-testid="verdict-hidden"', count=2)

    def test_a_blind_label_keeps_them_hidden_in_a_new_session(self):
        set_label(result=self.single, rep=1, user=self.reviewer, verdict="pass", blind=True)
        self.assertContains(self._run_page(), 'data-testid="verdict-hidden"', count=1)

    def test_another_member_still_sees_them(self):
        self.client.get(f"/runs/{self.run.id}/review/")
        self._member("other", "auditor")
        self.client.login(username="other", password="pw")
        self.assertNotContains(self._run_page(), 'data-testid="verdict-hidden"')


class BlindReviewDefaultTests(ReviewTestCase):
    def setUp(self):
        super().setUp()
        self.page = f"/runs/{self.run.id}/results/{self.single.id}/"

    def _turn_on(self):
        self.project.blind_review_default = True
        self.project.save()

    def test_off_by_default(self):
        self.assertFalse(self.project.blind_review_default)
        self.assertEqual(self.client.get(self.page).status_code, 200)

    def test_result_page_opens_blind_until_the_label_is_saved(self):
        self._turn_on()
        self.assertRedirects(self.client.get(self.page), self._review(self.single))
        self._click(self.single, "pass")
        self.assertContains(self.client.get(self.page), "Judge rationale")

    def test_normal_view_link_opens_the_normal_page(self):
        self._turn_on()
        self.assertContains(self.client.get(self._review(self.single)), f'href="{self.page}?view=normal"')
        self.assertEqual(self.client.get(f"{self.page}?view=normal").status_code, 200)

    def test_viewer_gets_the_normal_page(self):
        self._turn_on()
        self._member("reader", "viewer")
        self.client.login(username="reader", password="pw")
        self.assertEqual(self.client.get(self.page).status_code, 200)

    def test_failed_result_opens_the_normal_page(self):
        self._turn_on()
        self.single.status, self.single.result = "failed", {"error": "x"}
        self.single.save()
        self.assertEqual(self.client.get(self.page).status_code, 200)

    def test_admin_sets_it_and_auditor_cannot(self):
        url = f"/api/projects/{self.project.id}/"
        body = {"blind_review_default": True}
        self.assertEqual(self.client.patch(url, body, content_type="application/json").status_code, 403)
        admin = self._member("boss", "admin")
        self.client.force_login(admin)
        self.assertTrue(self.client.patch(url, body, content_type="application/json").json()["blind_review_default"])
        self.project.refresh_from_db()
        self.assertTrue(self.project.blind_review_default)
