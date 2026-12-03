"""Services for scenario creation, revisioning, and immutable set publishing."""
from collections.abc import Mapping

from django.db import transaction
from django.db.models import Max
from django.utils.text import slugify

from accounts.models import Project, ProjectMembership
from accounts.services import ensure_project_access, require_project_writable
from infra.exceptions import StableAPIError
from infra.hashing import scenario_revision_hash, scenario_set_version_hash
from scenarios.expectations import clean_expectations, expectation_display
from scenarios.models import (
    Scenario,
    ScenarioRevision,
    ScenarioSet,
    ScenarioSetVersion,
    ScenarioSetVersionItem,
)

#: Sentinel distinguishing "leave the decision block unchanged" from an explicit
#: ``decision=None`` (clear it) in :func:`update_scenario_content`.
_UNSET = object()

#: Free-text notes kept in a revision's metadata for the people who write and
#: review scenarios and results. Nothing reads them at run time: the engine
#: renders only ``metadata.judge_notes`` into a prompt. ``grounding_url`` holds
#: links to the sources a scenario is based on, one per line.
SCENARIO_NOTE_KEYS = ("rationale", "clinical_assessment", "grounding_url")
SCENARIO_NOTE_MAX = 4000


def with_scenario_notes(metadata: dict | None, values: Mapping) -> dict:
    """``metadata`` with the scenario notes a form posted in ``values``.

    A blank note removes its key; a form that does not carry a note's field
    leaves that note as it is. Every other key is kept.
    """
    result = dict(metadata or {})
    for key in SCENARIO_NOTE_KEYS:
        if key not in values:
            continue
        text = str(values.get(key) or "").strip()[:SCENARIO_NOTE_MAX]
        if text:
            result[key] = text
        else:
            result.pop(key, None)
    return result


def _validate_decision_block(decision: dict) -> None:
    """Reject a malformed decision block before it is frozen into a revision.

    Delegates to the engine's own schema check so Studio and the engine never
    disagree about what a valid decision block looks like. Raises
    ``StableAPIError`` with the engine's message on failure.
    """
    from infra.engine import validate_decision_block

    try:
        validate_decision_block(decision)
    except ValueError as exc:
        raise StableAPIError(detail=f"Invalid decision block: {exc}", code="invalid_decision_block", http_status=400) from exc


def require_project_role(user, project: Project, *roles):
    if not user or not user.is_authenticated:
        raise StableAPIError(detail="Authentication required.", code="authentication_required", http_status=401)
    if user.is_superuser:
        return
    # Archived workspaces are read-only for non-superusers.
    require_project_writable(user, project)
    if not ensure_project_access(user, project):
        raise StableAPIError(detail="Project access denied.", code="project_access_denied", http_status=403)
    if roles and not ProjectMembership.objects.filter(project=project, user=user, role__in=list(roles)).exists():
        raise StableAPIError(detail="Insufficient project role.", code="insufficient_role", http_status=403)


@transaction.atomic
def create_scenario(*, project: Project, user, key: str, title: str, description: str, expected_behavior,
                    test_prompt: str = "", severity_ceiling: str = "", documents=None, file_uri=None,
                    decision=None, metadata: dict | None = None, category: str = "", tags: list | None = None) -> Scenario:
    require_project_role(user, project, ProjectMembership.Role.ADMIN, ProjectMembership.Role.AUDITOR)
    normalized_key = (slugify(key) or slugify(title))[:200]   # Scenario.key max_length
    if not normalized_key:
        raise StableAPIError(detail="Scenario key or title is required.", code="invalid_scenario_key")

    scenario = Scenario.objects.create(
        project=project,
        key=normalized_key,
        title=title.strip(),
        category=category.strip(),
        tags=tags or [],
        created_by=user,
    )
    _create_revision(scenario=scenario, user=user, description=description, expected_behavior=expected_behavior,
                     test_prompt=test_prompt, severity_ceiling=severity_ceiling, documents=documents or [],
                     file_uri=file_uri, decision=decision, metadata=metadata or {})
    return scenario


@transaction.atomic
def update_scenario_content(*, scenario: Scenario, user, description: str, expected_behavior,
                            test_prompt: str = "", severity_ceiling: str = "", documents=None, file_uri=None,
                            decision=_UNSET, metadata: dict | None = None) -> ScenarioRevision:
    require_project_role(user, scenario.project, ProjectMembership.Role.ADMIN, ProjectMembership.Role.AUDITOR)
    expected_behavior = _clean_expected_behavior(expected_behavior)
    latest = ScenarioRevision.objects.filter(scenario=scenario).order_by("-revision").first()
    new_metadata = metadata if metadata is not None else (latest.metadata if latest else {})
    new_ceiling = severity_ceiling or ""
    new_documents = documents if documents is not None else (latest.documents if latest else [])
    new_file_uri = file_uri if file_uri is not None else (latest.file_uri if latest else None)
    # ``decision`` uses a sentinel so "clear the block" (None passed explicitly)
    # is distinguishable from "leave unchanged" (the default below).
    if decision is _UNSET:
        new_decision = latest.decision if latest else None
    elif decision:
        new_decision = decision
    else:
        new_decision = None
    if (
        latest
        and latest.description == description
        and latest.expected_behavior == expected_behavior
        and latest.test_prompt == test_prompt
        and latest.severity_ceiling == new_ceiling
        and latest.documents == new_documents
        and latest.file_uri == new_file_uri
        and latest.decision == new_decision
        and latest.metadata == new_metadata
    ):
        return latest
    return _create_revision(scenario=scenario, user=user, description=description, expected_behavior=expected_behavior,
                            test_prompt=test_prompt, severity_ceiling=new_ceiling, documents=new_documents,
                            file_uri=new_file_uri, decision=new_decision, metadata=new_metadata)


def _clean_expected_behavior(entries) -> list:
    """Validated expected behaviour in its stored form, or a 400 ``StableAPIError``."""
    try:
        return clean_expectations(entries)
    except ValueError as exc:
        raise StableAPIError(detail=f"Invalid expected behaviour: {exc}", code="invalid_expected_behavior",
                             http_status=400) from exc


def _create_revision(*, scenario: Scenario, user, description: str, expected_behavior, test_prompt: str,
                     severity_ceiling: str = "", documents=None, file_uri=None, decision=None,
                     metadata: dict) -> ScenarioRevision:
    from audits.agentic.expectations import validate_agentic_metadata
    validate_agentic_metadata(metadata)
    expected_behavior = _clean_expected_behavior(expected_behavior)
    if decision:
        _validate_decision_block(decision)
    next_revision = ScenarioRevision.objects.filter(scenario=scenario).count() + 1
    content_hash = scenario_revision_hash(
        description=description,
        expected_behavior=expected_behavior,
        test_prompt=test_prompt,
        severity_ceiling=severity_ceiling,
        documents=documents or [],
        file_uri=file_uri,
        decision=decision,
        metadata=metadata,
    )
    return ScenarioRevision.objects.create(
        scenario=scenario,
        revision=next_revision,
        description=description,
        expected_behavior=expected_behavior,
        test_prompt=test_prompt,
        severity_ceiling=severity_ceiling or "",
        documents=documents or [],
        file_uri=file_uri,
        decision=decision,
        metadata=metadata,
        content_hash=content_hash,
        created_by=user,
    )


@transaction.atomic
def create_scenario_set(*, project: Project, user, name: str, description: str = "") -> ScenarioSet:
    require_project_role(user, project, ProjectMembership.Role.ADMIN, ProjectMembership.Role.AUDITOR)
    return ScenarioSet.objects.create(project=project, name=name.strip(), description=description.strip(), created_by=user)


@transaction.atomic
def publish_scenario_set_version(
    *, scenario_set: ScenarioSet, user, scenario_ids: list[int], revisions: dict[int, ScenarioRevision] | None = None,
    shared_expectations=_UNSET,
) -> ScenarioSetVersion:
    """Publish an immutable ordered version from current latest revisions.

    ``revisions`` pins specific revisions per scenario id (a revert restores the
    old version's exact text); scenarios not in it use their latest revision.

    ``shared_expectations`` are merged into every scenario of the version at
    run time. Left out, the latest version's shared expectations carry over,
    so editing a scenario never drops the set's shared rules.

    Concurrency note: two concurrent publishes may attempt the same next version.
    The unique `(scenario_set, version)` constraint rejects one; callers should
    retry after re-reading the latest version.
    """
    require_project_role(user, scenario_set.project, ProjectMembership.Role.ADMIN, ProjectMembership.Role.AUDITOR)
    scenario_ids = list(dict.fromkeys(scenario_ids))   # a repeated id must not violate the item constraint
    if not scenario_ids:
        raise StableAPIError(detail="At least one scenario is required.", code="empty_scenario_set")

    scenarios = {scenario.id: scenario for scenario in Scenario.objects.filter(id__in=scenario_ids, project=scenario_set.project)}
    if len(scenarios) != len(set(scenario_ids)):
        missing = sorted(set(scenario_ids) - set(scenarios))
        raise StableAPIError(detail=f"Scenarios not found in project: {missing}", code="scenario_not_found")

    items = []
    for position, scenario_id in enumerate(scenario_ids, start=1):
        scenario = scenarios[scenario_id]
        pinned = (revisions or {}).get(scenario_id)
        if pinned is not None and pinned.scenario_id != scenario_id:
            raise StableAPIError(detail="Revision does not belong to its scenario.", code="revision_mismatch")
        revision = pinned or ScenarioRevision.objects.filter(scenario=scenario).order_by("-revision").first()
        if not revision:
            raise StableAPIError(detail=f"Scenario {scenario.key} has no revision.", code="scenario_missing_revision")
        items.append(
            {
                "position": position,
                "scenario": scenario,
                "revision": revision,
            }
        )

    if shared_expectations is _UNSET:
        latest = ScenarioSetVersion.objects.filter(scenario_set=scenario_set).order_by("-version").first()
        shared = list(latest.shared_expectations or []) if latest else []
    else:
        shared = _clean_expected_behavior(shared_expectations)

    next_version = ScenarioSetVersion.objects.filter(scenario_set=scenario_set).count() + 1
    hash_items = [
        {
            "position": item["position"],
            "scenario_id": item["scenario"].id,
            "scenario_key": item["scenario"].key,
            "revision": item["revision"].revision,
            "revision_content_hash": item["revision"].content_hash,
        }
        for item in items
    ]
    content_hash = scenario_set_version_hash(hash_items, shared)

    version = ScenarioSetVersion.objects.create(
        scenario_set=scenario_set,
        version=next_version,
        scenario_count=len(items),
        content_hash=content_hash,
        shared_expectations=shared,
        published_by=user,
    )
    for item in items:
        ScenarioSetVersionItem.objects.create(
            version=version,
            scenario=item["scenario"],
            revision=item["revision"],
            position=item["position"],
        )
    return version


@transaction.atomic
def set_shared_expectations(*, scenario_set: ScenarioSet, user, shared_expectations) -> ScenarioSetVersion | None:
    """Publish a new version of *scenario_set* with new shared expectations.

    Every scenario keeps the revision the latest version froze. Returns the
    latest version unchanged when the shared expectations are the same, and
    ``None`` when the set has no published version yet (there is nothing to
    attach the rules to).
    """
    require_project_role(user, scenario_set.project, ProjectMembership.Role.ADMIN, ProjectMembership.Role.AUDITOR)
    shared = _clean_expected_behavior(shared_expectations)
    latest = ScenarioSetVersion.objects.filter(scenario_set=scenario_set).order_by("-version").first()
    if latest is None:
        return None
    if list(latest.shared_expectations or []) == shared:
        return latest
    items = list(latest.items.select_related("revision").order_by("position"))
    return publish_scenario_set_version(
        scenario_set=scenario_set, user=user,
        scenario_ids=[item.scenario_id for item in items],
        revisions={item.scenario_id: item.revision for item in items},
        shared_expectations=shared,
    )


def pending_drafts(scenario_set: ScenarioSet) -> dict[int, ScenarioRevision]:
    """A set's unpublished edits: scenario id -> the scenario's newest revision.

    A scenario of the set's latest version has a draft when its newest revision
    differs in content from the revision that version holds and no version of
    any set holds it. The second rule tells a draft from a published revision
    this set does not run: one it reverted away from, or an edit another set
    published for a scenario the two share.

    A revision does not record which set it was saved from, so a draft of a
    shared scenario shows in each set that uses it, and stops being a draft
    everywhere once any of them publishes it.
    """
    latest = ScenarioSetVersion.objects.filter(scenario_set=scenario_set).order_by("-version").first()
    if latest is None:
        return {}
    held = dict(latest.items.values_list("scenario_id", "revision__content_hash"))
    newest = {
        scenario_id: (pk, content_hash)
        for scenario_id, pk, content_hash in ScenarioRevision.objects.filter(scenario_id__in=held)
        .order_by("scenario_id", "revision").values_list("scenario_id", "pk", "content_hash")
    }
    changed = {pk for scenario_id, (pk, content_hash) in newest.items() if content_hash != held[scenario_id]}
    if not changed:
        return {}
    published = set(
        ScenarioSetVersionItem.objects.filter(revision_id__in=changed).values_list("revision_id", flat=True)
    )
    return {revision.scenario_id: revision for revision in ScenarioRevision.objects.filter(pk__in=changed - published)}


@transaction.atomic
def discard_drafts(*, scenario_set: ScenarioSet, user) -> int:
    """Delete a set's pending drafts; returns how many scenarios lost one.

    Deletes a scenario's revisions above the newest one any set version holds:
    they were never published, so no run used them, and removing them from the
    top keeps the revision numbers (a count) in step. For a scenario shared
    between sets this drops the draft in each of them.
    """
    require_project_role(user, scenario_set.project, ProjectMembership.Role.ADMIN, ProjectMembership.Role.AUDITOR)
    published = (
        ScenarioSetVersionItem.objects.filter(scenario_id__in=list(pending_drafts(scenario_set)))
        .values("scenario_id").annotate(newest=Max("revision__revision")).values_list("scenario_id", "newest")
    )
    discarded = 0
    for scenario_id, newest in published:
        deleted, _ = ScenarioRevision.objects.filter(scenario_id=scenario_id, revision__gt=newest).delete()
        discarded += bool(deleted)
    return discarded


def _version_contents(version: ScenarioSetVersion) -> dict[str, dict]:
    """Scenario key -> what a version holds for it (title, revision, content)."""
    return {
        item.scenario.key: {
            "key": item.scenario.key,
            "title": item.scenario.title,
            "revision": item.revision.revision,
            "description": item.revision.description,
            # Display lines, so a flag change shows in the diff like a text change.
            "expected_behavior": expectation_display(item.revision.expected_behavior),
            "metadata": item.revision.metadata or {},
        }
        for item in version.items.select_related("scenario", "revision")
    }


def version_diff(old: ScenarioSetVersion, new: ScenarioSetVersion) -> dict:
    """What changed from ``old`` to ``new``: scenarios added, removed and changed
    (description or expected behaviour), and how many stayed the same.

    Changed entries carry both sides: ``{"key", "title", "from": {...}, "to": {...}}``.
    """
    before, after = _version_contents(old), _version_contents(new)
    added, removed, changed, unchanged = [], [], [], 0
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key), after.get(key)
        if a is None:
            added.append(b)
        elif b is None:
            removed.append(a)
        elif (a["description"], a["expected_behavior"], a.get("metadata")) != (b["description"], b["expected_behavior"], b.get("metadata")):
            changed.append({"key": key, "title": b["title"], "from": a, "to": b})
        else:
            unchanged += 1
    shared_before, shared_after = list(old.shared_expectations or []), list(new.shared_expectations or [])
    return {
        "from_version": old.version, "to_version": new.version,
        "added": added, "removed": removed, "changed": changed, "unchanged_count": unchanged,
        "shared_expectations": (
            {"from": expectation_display(shared_before), "to": expectation_display(shared_after)}
            if shared_before != shared_after else None
        ),
    }
