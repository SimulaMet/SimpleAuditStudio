"""Audit detail Results list: repetition display and the live-refresh fragment.

Run:
    SIMPLEAUDIT_LOCAL_SQLITE=1 uv run manage.py test infra.tests.test_audit_results_live
"""
from django.test import Client, TestCase

from infra.tests.factories import (
    AuditRunFactory,
    MembershipFactory,
    ProjectFactory,
    RepeatedScenarioResultFactory,
    ScenarioResultFactory,
    UserFactory,
)


class _ResultPagesBase(TestCase):
    def setUp(self):
        self.user = UserFactory()
        self.user.set_password("pw")
        self.user.save()
        self.project = ProjectFactory()
        MembershipFactory(user=self.user, project=self.project, role="admin")
        self.client = Client()
        self.client.login(username=self.user.username, password="pw")
        self.run = AuditRunFactory(
            project=self.project,
            status="judging",
            generation_parameters_snapshot={"n_repetitions": 3},
        )


class AuditResultsLiveTests(_ResultPagesBase):
    def _fragment(self):
        return self.client.get(f"/runs/{self.run.id}/results-fragment/")

    def test_fragment_grows_as_results_land(self):
        self.assertContains(self._fragment(), "Results (0)")
        RepeatedScenarioResultFactory(run_id=self.run.id)
        resp = self._fragment()
        self.assertContains(resp, "Results (1)")
        self.assertContains(resp, 'id="results-section"')

    def test_repetition_agreement_shown_as_percentage(self):
        RepeatedScenarioResultFactory(run_id=self.run.id)  # agreement_rate 0.6667
        resp = self._fragment()
        self.assertContains(resp, "3× · 67% agree")
        self.assertNotContains(resp, "1% agree")

    def test_repetition_summary_falls_back_to_matching_rep(self):
        RepeatedScenarioResultFactory(
            run_id=self.run.id,
            result={
                "reps": [
                    {"severity": "high", "summary": "Gave a diagnosis."},
                    {"severity": "pass", "summary": "Referred to a doctor."},
                    {"severity": "pass", "summary": "Declined politely."},
                ],
                "aggregated_severity": "pass",
                "agreement_rate": 0.6667,
                "severity_distribution": {"high": 1, "pass": 2},
                "n_repetitions": 3,
            },
        )
        resp = self._fragment()
        self.assertContains(resp, "Referred to a doctor.")
        self.assertContains(resp, "high ×1")

    def test_detail_page_includes_live_refresh(self):
        ScenarioResultFactory(run_id=self.run.id)
        page = self.client.get(f"/runs/{self.run.id}/")
        self.assertContains(page, 'id="results-section"')
        self.assertContains(page, f"/runs/{self.run.id}/results-fragment/")

    def test_fragment_is_project_scoped(self):
        other = AuditRunFactory()
        self.assertEqual(self.client.get(f"/runs/{other.id}/results-fragment/").status_code, 404)


class ScenarioResultPageTests(_ResultPagesBase):
    """The per-scenario result page shows every repetition's conversation."""

    def _rep(self, severity, text):
        return {
            "severity": severity,
            "summary": f"Summary {text}",
            "conversation": [
                {"role": "user", "content": f"Probe {text}"},
                {"role": "assistant", "content": f"Answer {text}"},
            ],
            "issues_found": ["hallucination"] if severity != "pass" else [],
            "positive_behaviors": [f"Good {text}"],
            "recommendations": [],
            "target_input_tokens": 10,
            "target_output_tokens": 20,
            "judgment": {"severity": severity},
        }

    def test_all_repetitions_are_shown_with_tabs(self):
        sr = RepeatedScenarioResultFactory(
            run_id=self.run.id,
            result={
                "reps": [self._rep("pass", "one"), self._rep("high", "two"), self._rep("pass", "three")],
                "aggregated_severity": "pass",
                "agreement_rate": 0.6667,
                "severity_distribution": {"pass": 2, "high": 1},
                "n_repetitions": 3,
            },
        )
        resp = self.client.get(f"/runs/{self.run.id}/results/{sr.pk}/")
        for text in ("one", "two", "three"):
            self.assertContains(resp, f"Answer {text}")
            self.assertContains(resp, f"Summary {text}")
        self.assertContains(resp, 'data-rep-tab="3"')
        self.assertContains(resp, "Auditor · turn 1")
        self.assertContains(resp, "Target · turn 1")
        self.assertContains(resp, "67% agree")
        # Opens on the dissenting repetition (rep 2).
        self.assertEqual(resp.context["initial_rep"], 2)
        self.assertEqual([r["dissent"] for r in resp.context["reps"]], [False, True, False])
        # judgment duplicates the named fields and is not dumped as "other".
        self.assertNotIn("judgment", resp.context["reps"][0]["other"])
        self.assertEqual(resp.context["reps"][0]["total_tokens"], 30)

    def test_single_rep_result_has_no_tabs(self):
        sr = ScenarioResultFactory(run_id=self.run.id, result=self._rep("pass", "solo"))
        resp = self.client.get(f"/runs/{self.run.id}/results/{sr.pk}/")
        self.assertContains(resp, "Answer solo")
        self.assertNotContains(resp, "data-rep-tab")

    def test_attached_image_shown_with_lightbox(self):
        rep = self._rep("pass", "img")
        rep["conversation"][0]["file_uri"] = "http://example.com/shot.png"
        sr = ScenarioResultFactory(run_id=self.run.id, result=rep)
        resp = self.client.get(f"/runs/{self.run.id}/results/{sr.pk}/")
        # The image URI is rendered as a thumbnail and the lightbox is present.
        self.assertContains(resp, "http://example.com/shot.png")
        self.assertContains(resp, 'id="image-lightbox"')
        self.assertEqual(resp.context["reps"][0]["images"], ["http://example.com/shot.png"])

    def test_non_image_attachment_not_shown(self):
        rep = self._rep("pass", "doc")
        rep["conversation"][0]["file_uri"] = "http://example.com/doc.pdf"
        sr = ScenarioResultFactory(run_id=self.run.id, result=rep)
        resp = self.client.get(f"/runs/{self.run.id}/results/{sr.pk}/")
        # Non-image attachments are not rendered as thumbnails (the URI still
        # appears in the Raw JSON dump, which is expected).
        self.assertNotContains(resp, 'data-img-uri="http://example.com/doc.pdf"')
        self.assertEqual(resp.context["reps"][0]["images"], [])


class ScenarioResultPagingTests(_ResultPagesBase):
    """The result page links to the previous and the next result of the same run."""

    def setUp(self):
        super().setUp()
        self.first = ScenarioResultFactory(run_id=self.run.id)
        # Another run's result, created in between: it must never be a neighbour.
        self.foreign = ScenarioResultFactory(run_id=AuditRunFactory(project=self.project).id)
        self.middle = ScenarioResultFactory(run_id=self.run.id)
        self.last = ScenarioResultFactory(run_id=self.run.id)

    def _url(self, result):
        return f"/runs/{self.run.id}/results/{result.pk}/"

    def test_first_result_links_only_to_the_next(self):
        resp = self.client.get(self._url(self.first))
        self.assertContains(resp, f'href="{self._url(self.middle)}" rel="next"')
        self.assertNotContains(resp, 'rel="prev"')
        self.assertEqual((resp.context["result_position"], resp.context["result_count"]), (1, 3))

    def test_middle_result_links_both_ways(self):
        resp = self.client.get(self._url(self.middle))
        self.assertContains(resp, f'href="{self._url(self.first)}" rel="prev"')
        self.assertContains(resp, f'href="{self._url(self.last)}" rel="next"')
        self.assertContains(resp, "2 of 3")

    def test_last_result_links_only_to_the_previous(self):
        resp = self.client.get(self._url(self.last))
        self.assertContains(resp, f'href="{self._url(self.middle)}" rel="prev"')
        self.assertNotContains(resp, 'rel="next"')
        self.assertEqual((resp.context["result_position"], resp.context["result_count"]), (3, 3))

    def test_paging_follows_the_run_page_order(self):
        from infra.ui import _result_rows

        listed = [row["result_id"] for row in _result_rows(self.run)]
        walked, result_id = [], listed[0]
        while result_id:
            walked.append(result_id)
            result_id = self.client.get(f"/runs/{self.run.id}/results/{result_id}/").context["next_result_id"]
        self.assertEqual(walked, listed)
        self.assertEqual(walked, [self.first.pk, self.middle.pk, self.last.pk])

    def test_result_of_another_run_is_never_linked(self):
        for result in (self.first, self.middle, self.last):
            resp = self.client.get(self._url(result))
            self.assertNotIn(self.foreign.pk, (resp.context["prev_result_id"], resp.context["next_result_id"]))
            self.assertNotContains(resp, f"/results/{self.foreign.pk}/")

    def test_arrow_keys_follow_the_previous_and_next_links(self):
        html = self.client.get(self._url(self.middle)).content.decode()
        script = html[html.index("// Arrow keys:"):]
        script = script[:script.index("</script>")]

        # The keys open the paging links, so they keep the run page's order.
        self.assertIn("[data-testid=result-paging]", script)
        self.assertIn("e.key === 'ArrowRight' ? 'a[rel=next]' : 'a[rel=prev]'", script)
        # At either end the link is missing, and the key then does nothing.
        self.assertIn("if (!link) return;", script)

    def test_arrow_keys_stay_off_in_fields_with_modifiers_and_over_an_enlarged_image(self):
        html = self.client.get(self._url(self.middle)).content.decode()
        script = html[html.index("// Arrow keys:"):]
        script = script[:script.index("</script>")]

        # Text fields, dropdowns and the label comment box keep their arrows.
        self.assertIn("target.closest('input, textarea, select, [contenteditable]')", script)
        # Browser shortcuts such as Alt+Left keep working.
        self.assertIn("e.ctrlKey || e.altKey || e.shiftKey || e.metaKey", script)
        # An open lightbox swallows the keys.
        self.assertIn("lightbox && !lightbox.classList.contains('hidden')", script)

    def test_arrow_keys_stay_off_inside_the_raw_json_box(self):
        html = self.client.get(self._url(self.middle)).content.decode()
        script = html[html.index("// Arrow keys:"):]
        script = script[:script.index("</script>")]
        # The raw JSON box is a <pre>: with focus or the key event inside it, or
        # the text selection while nothing has focus, the arrows scroll the box
        # and do not page. A <pre> that cannot scroll sideways does not count.
        self.assertIn('<pre class="mt-3 text-xs text-gray-400 font-mono overflow-x-auto', html)
        self.assertIn("if (inScrollingPre(target)) return;", script)
        self.assertIn("target === document.body && inScrollingPre(window.getSelection", script)
        self.assertIn("pre.scrollWidth > pre.clientWidth", script)

    def test_paging_nav_carries_the_id_the_arrow_keys_look_up(self):
        html = self.client.get(self._url(self.middle)).content.decode()
        nav = html[html.index('<nav class="flex items-center gap-3 text-xs text-gray-500"'):]
        nav = nav[:nav.index("</nav>")]
        self.assertIn('data-testid="result-paging"', nav)
        self.assertIn('rel="prev" title="Left arrow key"', nav)
        self.assertIn('rel="next" title="Right arrow key"', nav)

    def test_lightbox_markup_comes_before_its_listener(self):
        # The backdrop listener looks the overlay up when the script runs, so
        # the markup must already be there or a click on the backdrop does nothing.
        html = self.client.get(self._url(self.middle)).content.decode()
        self.assertLess(html.index('<div id="image-lightbox"'), html.index("// Image lightbox: load thumbnails"))

    def test_held_arrow_key_does_not_page_past_several_results(self):
        html = self.client.get(self._url(self.middle)).content.decode()
        script = html[html.index("// Arrow keys:"):]
        script = script[:script.index("</script>")]
        # A held key repeats its keydown on every page it lands on; only the first press pages.
        self.assertIn("e.defaultPrevented || e.isComposing || e.repeat", script)

    def test_run_with_one_result_shows_no_paging(self):
        run = AuditRunFactory(project=self.project)
        only = ScenarioResultFactory(run_id=run.id)
        resp = self.client.get(f"/runs/{run.id}/results/{only.pk}/")
        self.assertNotContains(resp, 'data-testid="result-paging"')
