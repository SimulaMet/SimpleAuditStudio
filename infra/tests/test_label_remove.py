"""A reviewer removes their own human label: from the result page and in review mode."""
from django.test import Client

from audits.labels import calibration, set_label
from audits.models import HumanLabel
from infra.tests.test_review_mode import RATIONALE, ReviewTestCase, _graded


class LabelRemoveTestCase(ReviewTestCase):
    def _remove_url(self, label, result=None):
        return f"/runs/{self.run.id}/results/{(result or self.single).id}/labels/{label.id}/remove/"

    def _result_page(self, result=None):
        return f"/runs/{self.run.id}/results/{(result or self.single).id}/"


class OwnerRemovesTests(LabelRemoveTestCase):
    def test_owner_removes_their_label_from_the_result_page(self):
        label = set_label(result=self.single, rep=1, user=self.reviewer, verdict="high", comment="Looked at it.")

        response = self.client.post(self._remove_url(label))

        self.assertRedirects(response, f"{self._result_page()}#rep-1", fetch_redirect_response=False)
        self.assertFalse(HumanLabel.objects.filter(pk=label.pk).exists())

    def test_owner_removes_their_label_in_review_mode_and_the_judge_is_hidden_again(self):
        self._click(self.single, "critical")
        label = self._label()
        self.assertIn(RATIONALE, self.client.get(self._review(self.single)).content.decode())

        response = self.client.post(self._remove_url(label), {"review": "1"})

        self.assertRedirects(response, f"{self._review(self.single)}#rep-1", fetch_redirect_response=False)
        self.assertFalse(HumanLabel.objects.filter(pk=label.pk).exists())
        html = self.client.get(self._review(self.single)).content.decode()
        self.assertIn('data-testid="review-judge-hidden"', html)
        self.assertNotIn(RATIONALE, html)


class OthersCannotRemoveTests(LabelRemoveTestCase):
    def test_another_reviewer_gets_403_and_the_label_stays(self):
        other = self._member("other", "auditor")
        label = set_label(result=self.single, rep=1, user=other, verdict="pass")

        response = self.client.post(self._remove_url(label))

        self.assertEqual(response.status_code, 403)
        self.assertTrue(HumanLabel.objects.filter(pk=label.pk).exists())

    def test_a_workspace_admin_gets_403_on_someone_elses_label(self):
        label = set_label(result=self.single, rep=1, user=self.reviewer, verdict="high")
        self._member("boss", "admin")
        admin = Client()
        admin.login(username="boss", password="pw")

        response = admin.post(self._remove_url(label))

        self.assertEqual(response.status_code, 403)
        self.assertTrue(HumanLabel.objects.filter(pk=label.pk).exists())

    def test_the_form_needs_a_csrf_token(self):
        label = set_label(result=self.single, rep=1, user=self.reviewer, verdict="high")
        strict = Client(enforce_csrf_checks=True)
        strict.login(username="reviewer", password="pw")

        response = strict.post(self._remove_url(label))

        self.assertEqual(response.status_code, 403)
        self.assertTrue(HumanLabel.objects.filter(pk=label.pk).exists())


class RemoveButtonTests(LabelRemoveTestCase):
    def test_result_page_offers_remove_for_own_label_only_and_asks_first(self):
        mine = set_label(result=self.single, rep=1, user=self.reviewer, verdict="high")
        theirs = set_label(result=self.single, rep=1, user=self._member("other", "auditor"), verdict="pass")

        html = self.client.get(self._result_page()).content.decode()

        self.assertIn(f'action="{self._remove_url(mine)}"', html)
        self.assertNotIn(self._remove_url(theirs), html)
        start = html.index(f'action="{self._remove_url(mine)}"')
        self.assertIn("data-confirm=", html[start:html.index(">", start)])

    def test_review_mode_offers_remove_once_the_transcript_has_the_reviewers_label(self):
        self.assertNotIn("/remove/", self.client.get(self._review(self.single)).content.decode())
        self._click(self.single, "critical")

        html = self.client.get(self._review(self.single)).content.decode()

        self.assertIn(f'action="{self._remove_url(self._label())}"', html)
        start = html.index(f'action="{self._remove_url(self._label())}"')
        self.assertIn("data-confirm=", html[start:html.index(">", start)])


class CalibrationFollowsTests(LabelRemoveTestCase):
    def test_calibration_numbers_drop_the_removed_label(self):
        other = _graded(self.run, severity="pass")
        self._click(self.single, "high")
        self._click(other, "pass")
        set_label(result=self.repeated, rep=1, user=self.reviewer, verdict="high")
        page = f"/runs/{self.run.id}/calibration/"
        self.assertIn("2 of the 3 labels compared here were given blind", self.client.get(page).content.decode())

        self.client.post(self._remove_url(self._label()), {"review": "1"})

        self.assertEqual(calibration(self.run)["blind"], {"k": 1, "n": 2})
        self.assertIn("1 of the 2 labels compared here were given blind", self.client.get(page).content.decode())
