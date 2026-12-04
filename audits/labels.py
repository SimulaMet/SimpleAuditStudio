"""Human labels: a reviewer's own verdict and comment on a judged transcript."""
from __future__ import annotations

from collections import Counter

from django.db import transaction

from accounts.models import ProjectMembership
from audits.events import ScenarioResult
from audits.models import AuditRun, HumanLabel
from infra.exceptions import StableAPIError
from scenarios.services import require_project_role

COMMENT_MAX = 5000
# SimpleAudit's word for "looked, could not decide", an answer on every scale.
UNSURE = "unsure"


def run_scale(run: AuditRun) -> dict:
    """The scale ``run``'s judge is checked on (``infra.engine.label_scale``).

    A pass/fail judge is labelled on its own levels, any other judge on the
    severity ladder. The rules shown to a reviewer use the criteria the run
    froze, so they are the ones its judge was given.
    """
    from infra import engine

    judge = (run.judge_config_snapshot or {}).get("judge") or {}
    return engine.label_scale(_scale_name(run), judge.get("criteria") or "")


def _scale_name(run: AuditRun) -> str:
    from judges.services import label_scale

    return label_scale(((run.judge_config_snapshot or {}).get("judge") or {}).get("spec") or {})


def transcript_run_id(run_id: int) -> int:
    """The run that produced the transcripts ``run_id`` grades.

    A rejudged run grades its source's transcripts
    (``runtime_metadata["rejudged_from"]``), also over a rejudge of a rejudge.
    Any other run is its own.
    """
    seen = {run_id}
    while True:
        metadata = AuditRun.objects.filter(pk=run_id).values_list("runtime_metadata", flat=True).first()
        source = ((metadata or {}).get("rejudged_from") or {}).get("run_id")
        if not source or source in seen:
            return run_id
        seen.add(source)
        run_id = source


def origin_result(result: ScenarioResult) -> ScenarioResult:
    """The result that first held ``result``'s transcript: itself, or for a
    rejudged run the same scenario's result in the run it leads back to."""
    source_run_id = transcript_run_id(result.run_id)
    if source_run_id == result.run_id:
        return result
    source = ScenarioResult.objects.filter(run_id=source_run_id, version_item_id=result.version_item_id).first()
    return source or result


def labels_by_rep(result: ScenarioResult) -> dict[int, list[HumanLabel]]:
    """The labels on ``result``'s transcripts, on every scale, per repetition number, oldest first."""
    by_rep: dict[int, list[HumanLabel]] = {}
    for label in HumanLabel.objects.filter(result=origin_result(result)).select_related("created_by"):
        by_rep.setdefault(label.rep, []).append(label)
    return by_rep


@transaction.atomic
def set_label(
    *, result: ScenarioResult, rep: int, user, verdict: str, comment: str | None = "", blind: bool = False,
) -> HumanLabel | None:
    """Save ``user``'s label for one transcript, replacing their earlier one.

    The label is on the scale of the run ``result`` belongs to (``run_scale``).
    A blank ``verdict`` removes it and returns ``None``. One label per
    reviewer, transcript and scale, so several reviewers can label the same
    result, and a label given under a judge on another scale is kept.
    ``comment=None`` keeps the comment the label has.

    ``blind`` says the page hid the judge's assessment (review mode). It
    holds for a new label only: in review mode the judge is shown once the
    transcript has the reviewer's label. Changing the verdict of a label
    makes it not blind; saving the same verdict again, or another comment,
    leaves the flag as it was.
    """
    run = AuditRun.objects.select_related("project").get(pk=result.run_id)
    require_project_role(user, run.project, ProjectMembership.Role.ADMIN, ProjectMembership.Role.AUDITOR)
    reps = (result.result or {}).get("reps")
    if not 1 <= rep <= (len(reps) if isinstance(reps, list) else 1):
        raise StableAPIError(detail="This result has no such repetition.", code="invalid_label")
    scale = run_scale(run)
    mine = {"result": origin_result(result), "rep": rep, "scale": scale["name"], "created_by": user}
    if not verdict:
        HumanLabel.objects.filter(**mine).delete()
        return None
    answers = [*scale["levels"], UNSURE]
    if verdict not in answers:
        raise StableAPIError(detail=f"Label must be one of {', '.join(answers)}.", code="invalid_label")
    existing = HumanLabel.objects.filter(**mine).first()
    if existing is None:
        blind_now = blind
    else:
        blind_now = existing.blind and existing.verdict == verdict
    defaults = {"verdict": verdict, "blind": blind_now}
    if comment is not None or existing is None:
        defaults["comment"] = (comment or "").strip()[:COMMENT_MAX]
    label, _ = HumanLabel.objects.update_or_create(**mine, defaults=defaults)
    return label


def judge_levels(result: ScenarioResult, scale: str) -> dict[int, str]:
    """The judge's verdict on each repetition of ``result``, as a level of
    ``scale`` (``infra.engine.judge_level``), read from the stored result.

    ``list_summary`` is not used: rows saved before it carried a pass/fail
    judge's verdict have only the severity there, which for a capped verdict
    is not the verdict.
    """
    from infra import engine

    data = result.result or {}
    reps = data.get("reps")
    trials = [rep for rep in reps if isinstance(rep, dict)] if isinstance(reps, list) else [data]
    return {number: engine.judge_level(_stored_verdict(trial), scale) for number, trial in enumerate(trials, start=1)}


def _stored_verdict(trial: dict, severity: str | None = None) -> dict:
    """What ``infra.engine.judge_level`` reads from one stored trial: its
    severity (or ``severity``), and a pass/fail judge's verdict and scale."""
    judgment = trial.get("judgment") if isinstance(trial.get("judgment"), dict) else {}
    stored = {"severity": severity if severity is not None else trial.get("severity")}
    if judgment.get("verdict_scale"):
        stored.update(verdict=judgment.get("verdict"), verdict_scale=judgment["verdict_scale"])
    return stored


def combined_verdict(result: ScenarioResult, severity: str, scale: dict) -> str:
    """The judge's verdict on the whole of ``result`` as a level of ``scale``
    (``run_scale``): ``severity`` is the combined severity the result page
    shows, read onto ``scale`` together with a pass/fail judge's own verdict
    where one is stored for the whole result.

    A repeated result stores the verdicts per repetition only. There the most
    common one counts and a tie goes to the stricter, as SimpleAudit combines
    the severities."""
    from infra import engine

    data = result.result or {}
    reps = data.get("reps")
    stored = [_stored_verdict(rep) for rep in reps if isinstance(rep, dict)] if isinstance(reps, list) else []
    if any(trial.get("verdict_scale") for trial in stored):
        counts = Counter(engine.judge_level(trial, scale["name"]) for trial in stored)
        # ERROR and ungraded rank above the levels, as in SimpleAudit.
        rank = {level: position for position, level in enumerate(scale["levels"])}
        return max(counts, key=lambda level: (counts[level], rank.get(level, len(rank))))
    return engine.judge_level(_stored_verdict(data, severity), scale["name"])


def _rep_count(summary: dict) -> int:
    reps = summary.get("reps") if summary.get("has_reps") else None
    return len(reps) if reps else 1


def has_judged_answer(severity) -> bool:
    """Whether a transcript the judge stored ``severity`` for can be labelled:
    it ran and was graded (no missing or ``ERROR`` severity)."""
    return bool(severity) and str(severity).strip().upper() != "ERROR"


def labellable_reps(status: str, summary: dict) -> list[int]:
    """The repetition numbers of a result a reviewer can label: none for a
    result that did not complete, else those with a judged answer
    (``has_judged_answer``), read from its ``list_summary``."""
    if status != "completed":
        return []
    trials = summary.get("reps") if summary.get("has_reps") else [summary]
    return [number for number, trial in enumerate(trials or [], start=1) if has_judged_answer((trial or {}).get("severity"))]


def _labelled_reps(result: ScenarioResult, user) -> set[int]:
    """The repetitions of ``result`` that ``user`` has labelled on the scale of its run."""
    run = AuditRun.objects.get(pk=result.run_id)
    return set(
        HumanLabel.objects.filter(result=origin_result(result), created_by=user, scale=_scale_name(run))
        .values_list("rep", flat=True)
    )


def has_label(result: ScenarioResult, rep: int, user) -> bool:
    """Whether ``user`` has labelled repetition ``rep`` of ``result`` on the scale of its run."""
    return rep in _labelled_reps(result, user)


def asks_for_comment(label: HumanLabel, judge: str | None) -> bool:
    """Whether review mode shows the comment box for ``label``: the judge's
    verdict does not match it, it is Unsure, or it has a comment."""
    return label.verdict == UNSURE or label.verdict != judge or bool(label.comment)


def next_rep_to_label(result: ScenarioResult, user, after: int) -> int | None:
    """The repetition of ``result`` that ``user`` should label next: the first
    one after ``after`` still without their label, else the first one before
    it; ``None`` when each one that can be labelled has their label."""
    done = _labelled_reps(result, user)
    todo = [rep for rep in labellable_reps(result.status, result.list_summary or {}) if rep not in done]
    return next((rep for rep in todo if rep > after), todo[0] if todo else None)


def first_unlabelled(run: AuditRun, user) -> tuple[int, int] | None:
    """``(result id, repetition)`` of the first transcript of ``run``, in the
    order the run page lists its results, that ``user`` has not labelled on
    the run's scale; ``None`` when every one has their label. Only
    transcripts that can be labelled count (``labellable_reps``)."""
    source_run_id = transcript_run_id(run.id)
    done = set(
        HumanLabel.objects.filter(result__run_id=source_run_id, created_by=user, scale=_scale_name(run))
        .values_list("result__version_item_id", "rep")
    )
    rows = (
        ScenarioResult.objects.filter(run_id=run.id).order_by("id")
        .values_list("id", "version_item_id", "status", "list_summary")
    )
    for result_id, item_id, status, summary in rows:
        for rep in labellable_reps(status, summary or {}):
            if (item_id, rep) not in done:
                return result_id, rep
    return None


def unlabelled_results(run: AuditRun, user) -> set[int]:
    """The ids of ``run``'s results with a transcript that can be labelled
    (``labellable_reps``) and does not have ``user``'s label on the run's scale."""
    done = set(
        HumanLabel.objects.filter(
            result__run_id=transcript_run_id(run.id), created_by=user, scale=_scale_name(run),
        ).values_list("result__version_item_id", "rep")
    )
    rows = ScenarioResult.objects.filter(run_id=run.id).values_list("id", "version_item_id", "status", "list_summary")
    return {
        result_id for result_id, item_id, status, summary in rows
        if any((item_id, rep) not in done for rep in labellable_reps(status, summary or {}))
    }


def start_blind_review(request, run_id: int) -> None:
    """Remember in the session that this user reviews ``run_id`` blind."""
    started = request.session.get("blind_review_runs", [])
    if run_id not in started:
        request.session["blind_review_runs"] = [*started, run_id]


def hidden_results(request, run: AuditRun) -> set[int]:
    """The results whose verdict the run page hides from this user: those they
    have not labelled, once they have started to review the run blind (opened
    review mode in this session, or given a blind label on it)."""
    if not request.user.is_authenticated:
        return set()
    started = run.id in request.session.get("blind_review_runs", []) or HumanLabel.objects.filter(
        result__run_id=transcript_run_id(run.id), created_by=request.user, scale=_scale_name(run), blind=True,
    ).exists()
    return unlabelled_results(run, request.user) if started else set()


def _verdicts(run_id: int) -> dict[str, dict]:
    """Each judged transcript of a run and what the judge stored for it:
    ``severity``, and a pass/fail judge's ``verdict`` and ``verdict_scale``.

    Keyed ``"<version item id>#<repetition number>"``, as the labels are, and
    read from ``list_summary`` so no transcript is loaded.
    """
    verdicts = {}
    rows = ScenarioResult.objects.filter(run_id=run_id).values_list("version_item_id", "list_summary")
    for item_id, summary in rows:
        summary = summary or {}
        trials = summary.get("reps") if summary.get("has_reps") else [summary]
        for number, trial in enumerate(trials or [], start=1):
            verdicts[f"{item_id}#{number}"] = trial
    return verdicts


def _same_transcript_runs(project_id: int, source_run_id: int) -> list[AuditRun]:
    """The run that produced the transcripts and every rejudge of it, oldest first."""
    found, frontier = [source_run_id], [source_run_id]
    while frontier:
        frontier = list(
            AuditRun.objects.filter(project_id=project_id, runtime_metadata__rejudged_from__run_id__in=frontier)
            .exclude(pk__in=found).values_list("pk", flat=True)
        )
        found += frontier
    return list(AuditRun.objects.filter(pk__in=found).order_by("id"))


def read_labels(labels, scale: str) -> dict[tuple, HumanLabel]:
    """The label SimpleAudit reads for each reviewer and transcript on
    ``scale``, as ``infra.engine.calibrate_judges`` picks it: a label on
    ``scale`` wins over one read from another scale, a label no reading
    reaches is skipped, and Unsure needs no reading. Keyed
    ``(reviewer id, "<version item id>#<repetition>")``."""
    from infra import engine

    labels = list(labels)
    readable = {name: engine.scale_reads(name, scale) for name in {label.scale for label in labels}}
    read: dict[tuple, HumanLabel] = {}
    for label in sorted(labels, key=lambda label: label.scale == scale):
        if label.verdict == UNSURE or readable[label.scale]:
            read[(label.created_by_id, f"{label.result.version_item_id}#{label.rep}")] = label
    return read


def calibration(run: AuditRun) -> dict | None:
    """How each judge tried on ``run``'s transcripts agrees with their human labels.

    The run that produced the transcripts and every rejudge of it graded the
    same conversations, so each gets a row against the same labels: label
    once, rejudge with another judge, and compare. Everything is compared on
    the scale of ``run``'s own judge (``run_scale``).

    Returns what ``infra.engine.calibrate_judges`` does, with ``scale`` (the
    scale's name) and ``rows``. A row is a judge's agreement plus its ``run``
    and the ``scale`` that judge grades on; the agreement is missing when its
    verdicts (or every label) cannot be read on the page's scale. ``None``
    when no transcript is labelled yet.
    """
    from infra import engine

    source_run_id = transcript_run_id(run.id)
    raters: dict[int | None, list[tuple[str, str, str]]] = {}
    labels = list(HumanLabel.objects.filter(result__run_id=source_run_id).select_related("result"))
    for label in labels:
        item = f"{label.result.version_item_id}#{label.rep}"
        raters.setdefault(label.created_by_id, []).append((item, label.verdict, label.scale))
    if not raters:
        return None
    members = _same_transcript_runs(run.project_id, source_run_id)
    scale = _scale_name(run)
    report = engine.calibrate_judges({member.id: _verdicts(member.id) for member in members}, list(raters.values()), scale)
    rows = [
        {"run": member, "scale": _scale_name(member), **(report["judges"].get(member.id) or {})}
        for member in members
    ]
    # The labels the comparison reads, as ``calibrate_judges`` picks them: one
    # per reviewer and transcript, a label on the page's scale winning over one
    # read from another scale, Unsure left out, and only on a transcript that
    # has a reference label. ``k`` of them were given blind.
    consensus = (report["reference"] or {}).get("consensus") or {}
    compared = [
        label for (_, item), label in read_labels(labels, scale).items()
        if label.verdict != UNSURE and item in consensus
    ]
    blind = {"k": sum(1 for label in compared if label.blind), "n": len(compared)}
    return {**report, "scale": scale, "rows": rows, "blind": blind}


def label_overview(run: AuditRun, report: dict | None) -> dict:
    """``run``'s labelled transcripts against its own judge, for the Calibration page.

    ``rows``: one per labelled transcript, in the order the run that produced
    the transcripts lists its results: ``item`` (``"<version item id>#<repetition>"``),
    ``rep``, ``result_id`` (this run's result, ``None`` while a rejudge has
    none for it yet), ``source_run_id`` and ``source_result_id`` (the result
    that holds the transcript), ``reviewers`` (the reference
    label of ``report``: the reviewers' median, as the agreement numbers
    use; ``unsure`` when every label read on the page's scale is Unsure;
    ``None`` when no label can be read on it), ``judge`` (this run's verdict as a level of
    that scale, ``infra.engine.judge_level``), ``compared`` (both are levels
    of the scale) and ``labels`` (each reviewer's label and comment).

    ``table``: the compared rows counted by the reviewers' label (rows) and
    the judge's verdict (columns), with totals. ``labelled`` of
    ``transcripts`` (those of the run that produced them) is how much of the
    run the numbers describe; ``unsure`` counts the transcripts labelled
    Unsure only.
    """
    from infra import engine

    scale = _scale_name(run)
    levels = list((report or {}).get("levels") or run_scale(run)["levels"])
    consensus = ((report or {}).get("reference") or {}).get("consensus") or {}
    by_item: dict[str, list[HumanLabel]] = {}
    labels = list(
        HumanLabel.objects.filter(result__run_id=transcript_run_id(run.id))
        .select_related("result", "created_by").order_by("created_at")
    )
    for label in labels:
        by_item.setdefault(f"{label.result.version_item_id}#{label.rep}", []).append(label)
    # What each reviewer's label on a transcript reads as here: a transcript
    # is Unsure when every label read on it is, as SimpleAudit counts it.
    read_by_item: dict[str, list[HumanLabel]] = {}
    for (_, item), label in read_labels(labels, scale).items():
        read_by_item.setdefault(item, []).append(label)
    verdicts = _verdicts(run.id)
    # When SimpleAudit cannot read this run's verdicts on the page's scale it
    # refuses the judge (``None`` in ``judges``); the table then counts none of
    # them either. Without a readable label ``judges`` is empty, which says
    # nothing about the judge.
    judge_unreadable = report is not None and run.id in report["judges"] and report["judges"][run.id] is None
    source_run_id = transcript_run_id(run.id)
    # The rows follow the labels, so a rejudge short of results (running, or
    # cancelled) still lists every labelled transcript; this run's result is
    # attached where it has one.
    here = dict(ScenarioResult.objects.filter(run_id=run.id).values_list("version_item_id", "id"))

    rows, transcripts = [], 0
    results = (
        ScenarioResult.objects.filter(run_id=source_run_id).order_by("id")
        .values_list("id", "version_item_id", "list_summary")
    )
    for source_result_id, item_id, summary in results:
        for rep in range(1, _rep_count(summary or {}) + 1):
            transcripts += 1
            item = f"{item_id}#{rep}"
            if item not in by_item:
                continue
            result_id = here.get(item_id)
            read = read_by_item.get(item, [])
            unsure_only = bool(read) and all(label.verdict == UNSURE for label in read)
            reviewers = consensus.get(item) or (UNSURE if unsure_only else None)
            judge = engine.judge_level(verdicts[item], scale) if item in verdicts else None
            rows.append({
                "item": item, "result_id": result_id, "rep": rep, "version_item_id": item_id,
                "source_run_id": source_run_id, "source_result_id": source_result_id,
                "reviewers": reviewers, "judge": judge,
                "compared": not judge_unreadable and reviewers in levels and judge in levels,
                "labels": by_item[item],
            })

    counts = {(human, judge): 0 for human in levels for judge in levels}
    for row in rows:
        if row["compared"]:
            counts[(row["reviewers"], row["judge"])] += 1
    table = {
        "levels": levels,
        "rows": [
            {
                "reviewers": human,
                "cells": [{"judge": judge, "count": counts[(human, judge)]} for judge in levels],
                "total": sum(counts[(human, judge)] for judge in levels),
            }
            for human in levels
        ],
        "totals": [sum(counts[(human, judge)] for human in levels) for judge in levels],
        "compared": sum(counts.values()),
    }
    return {
        "rows": rows, "table": table, "transcripts": transcripts, "labelled": len(rows),
        "unsure": sum(1 for row in rows if row["reviewers"] == UNSURE),
        # Listed but left out of the table: the judge gave no verdict the
        # page's scale has (error, ungraded, no result), or no label can be
        # read on that scale.
        "no_verdict": 0 if judge_unreadable else sum(
            1 for row in rows if row["reviewers"] in levels and not row["compared"]
        ),
        "judge_unreadable": judge_unreadable,
        "other_scale": sum(1 for row in rows if row["reviewers"] is None),
    }
