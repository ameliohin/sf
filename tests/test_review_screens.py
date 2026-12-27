"""The spec, plan and task review screens (roadmap 3.4-3.6)."""

from __future__ import annotations

from typing import Any

import httpx
from markupsafe import Markup

from sf.db import Pool
from sf.gate.store import ApprovalStore, Item, SnapshotStore, ThreadStore, content_hash
from sf.models.plan import TaskPlan
from sf.models.spec import parse_spec
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.inbox import Inbox
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.pipelines.planning.decomposer import PlanDraftStore
from sf.pipelines.planning.plan_md import render_plan
from sf.pipelines.planning.spec_writer import SpecDraftStore
from sf.web.review import (
    anchors,
    coverage,
    doc_diff,
    patch_lines,
    plan_changes,
    plan_graph,
    render_document,
    slug,
)
from tests.db_fixtures import new_feature
from tests.test_feature_actions import as_user, client, jobs, put
from tests.test_plan_flow import GOOD, task
from tests.test_spec_writer import spec

__all__ = ["client"]
S, T = FeatureState, TaskState
REPO = "o/r"
SPEC_ITEM = Item(repo=REPO, gate="spec", feature=3)


def plan(revision: int = 1, tasks: list[Any] | None = None) -> TaskPlan:
    return TaskPlan(feature=3, title="Tags", spec_version=1, spec_sha="abcdef123456",
                    revision=revision, tasks=tasks or GOOD)  # fmt: skip


# ---- what the screens compute ----------------------------------------------------------


def test_anchors_and_rendered_ids() -> None:
    text = spec()
    found = anchors(text)
    assert found[:2] == ["Problem", "Scope"] and "AC-1" in found
    html = render_document(text)
    assert f'<h3 id="{slug("AC-1")}">AC-1: Filter by two tags</h3>' in html
    assert 'class="language-yaml"' in html  # front matter as a block, not a paragraph
    assert "T2" in anchors(render_plan(plan()))
    escaped = render_document("## <script>alert(1)</script>\n")
    assert "<script>" not in escaped and "&lt;script&gt;" in escaped


def test_diffs() -> None:
    lines = doc_diff("a\nb\nc\n", "a\nB\nc\n")
    assert [(d.kind, d.text) for d in lines if d.kind != "hunk"] == [
        ("ctx", "a"), ("del", "b"), ("add", "B"), ("ctx", "c"),
    ]  # fmt: skip
    assert doc_diff("same\n", "same\n") == []
    patch = patch_lines("@@ -1,2 +1,3 @@\n x = 1\n+y = 2\n z = 3\n\\ No newline at end of file")
    assert [(p.kind, p.old, p.new) for p in patch] == [
        ("hunk", None, None), ("ctx", 1, 1), ("add", None, 2), ("ctx", 2, 3),
    ]  # fmt: skip
    assert patch_lines(None) == []


def test_coverage_changes_and_graph() -> None:
    cov = coverage(parse_spec(spec()), plan())
    assert [(c.ac, c.tasks) for c in cov] == [("AC-1", ["T1", "T2"])]
    assert coverage(parse_spec(spec()), plan(tasks=[task("T1", "p", implements=[])]))[0].tasks == []

    t3 = task("T3", "apps/notes-cli", title="Docs")
    dropped = GOOD[1].model_copy(update={"status": "cancelled", "reason": "folded into T1"})
    renamed = GOOD[0].model_copy(update={"title": "Core filter"})
    changes = plan_changes(plan(), plan(2, [renamed, dropped, t3]))
    assert [(c.key, c.change, c.what) for c in changes] == [
        ("T1", "modify", "title"), ("T2", "cancel", "folded into T1"), ("T3", "add", ""),
    ]  # fmt: skip
    assert {c.change for c in plan_changes(None, plan())} == {"add"}
    assert [c.change for c in plan_changes(plan(), plan(2, [GOOD[0]]))] == ["keep", "cancel"]

    evil = task("T1", "p", title="<b>x</b>")
    svg = plan_graph(plan(tasks=[evil, task("T2", "p", depends_on=["T1"])]), {"T1": "merged"})
    assert isinstance(svg, Markup) and "<b>" not in svg and "&lt;b&gt;" in svg
    assert svg.count("<line") == 1 and 'class="node node-merged"' in svg
    # T2 depends on T1, so it sits in the next column.
    assert 'x="8" y="8"' in svg and 'x="232" y="8"' in svg


# ---- the spec screen -------------------------------------------------------------------


async def at_spec_approval(pool: Pool) -> Any:
    feature = await new_feature(pool, 3, "Filter notes by several tags")
    drafts = SpecDraftStore(pool)
    common = {"repo": REPO, "number": 3, "version": 1, "path": "specs/3-tags/spec.md",
              "base_sha": "b", "summary": "s", "attempts": 1, "cost_usd": 0,
              "transcripts": []}  # fmt: skip
    revised = spec().replace("One tag is not enough.", "Zero tags: all.")
    first = await drafts.save(job_id=101, markdown=spec(), valid=True, issues=[], **common)
    second = await drafts.save(job_id=102, markdown=revised, valid=True, issues=[], **common)
    info = {"id": second.id, "version": 1, "path": second.path}
    feature = await put(pool, feature, S.SPEC_APPROVAL, spec_draft=info)
    return feature, first, second


async def test_spec_screen_shows_the_revision_threads_and_gate(
    pool: Pool, client: httpx.AsyncClient
) -> None:
    csrf = await as_user(pool, client, "alexander")
    feature, first, second = await at_spec_approval(pool)
    subject = content_hash(second.markdown)
    await put(pool, feature, S.SPEC_APPROVAL, gate={
        "kind": "spec", "subject": subject, "approved": False,
        "title": "Waiting for 2 of 2 approvals",
        "summary": "Waiting for: feature_owner ⏳ alexander",
    })  # fmt: skip
    await ThreadStore(pool).comment(SPEC_ITEM, "What about **zero** tags?",
                                    subject=content_hash(first.markdown), author="alexander",
                                    anchor="Problem", revision=first.id)  # fmt: skip

    page = (await client.get("/features/3/spec")).text
    assert "Spec v1" in page and "Waiting for 2 of 2 approvals" in page
    assert "Zero tags: all." in page and f'value="{subject}"' in page
    assert "<strong>zero</strong>" in page and f"on revision {first.id}" in page
    assert f"Changes from revision {first.id}" in page and "d-del" in page
    assert 'action="/features/3/spec/edit"' in page  # the owner may edit
    old = (await client.get(f"/features/3/spec?rev={first.id}")).text
    assert "An older revision" in old and 'action="/features/3/spec/decide"' not in old
    assert (await client.get("/features/3/spec?rev=999")).status_code == 404
    assert (await client.get("/features/3/plan")).status_code == 404  # no plan yet

    # A decision is pinned to the revision on screen.
    stale = await client.post(
        "/features/3/spec/decide",
        data={"csrf_token": csrf, "verdict": "approve", "subject": content_hash(first.markdown)},
    )
    assert stale.status_code == 409
    vague = await client.post(
        "/features/3/spec/decide",
        data={"csrf_token": csrf, "verdict": "request_changes", "subject": subject, "body": " "},
    )
    assert vague.status_code == 400
    ok = await client.post(
        "/features/3/spec/decide",
        data={"csrf_token": csrf, "verdict": "approve", "subject": subject},
    )
    assert ok.status_code == 303 and ok.headers["location"] == "/features/3/spec?queued=approve"
    [a] = await ApprovalStore(pool).for_item(SPEC_ITEM)
    assert (a.username, a.verdict, a.subject, a.revision) == ("alexander", "approve", subject,
                                                              second.id)  # fmt: skip
    assert ("gate.check", {"repo": REPO, "number": 3}) in await jobs(pool)
    page = (await client.get("/features/3/spec")).text
    assert f"revision {second.id}</a>" in page and "Withdraw my decision" in page

    # Threads: comment on a section, reply, resolve.
    await client.post(
        "/features/3/spec/comment",
        data={
            "csrf_token": csrf,
            "body": "AC-1 needs an example",
            "anchor": "AC-1",
            "rev": second.id,
        },
    )
    root = (await ThreadStore(pool).open_threads(SPEC_ITEM))[-1].root
    assert root.anchor == "AC-1" and root.revision == second.id
    await client.post(
        "/features/3/spec/comment",
        data={"csrf_token": csrf, "body": "Agreed", "parent": root.id, "rev": second.id},
    )
    await client.post("/features/3/spec/resolve", data={"csrf_token": csrf, "thread": root.id})
    [still_open] = await ThreadStore(pool).open_threads(SPEC_ITEM)
    assert still_open.root.anchor == "Problem"

    # An edit is queued for validation, from the revision on screen.
    edit = await client.post(
        "/features/3/spec/edit",
        data={"csrf_token": csrf, "subject": subject, "markdown": second.markdown + "\nMore.\n"},
    )
    assert edit.status_code == 303
    [(_, payload)] = [j for j in await jobs(pool) if j[0] == "spec.edit"]
    assert payload["base"] == second.id and payload["actor"] == "alexander"


async def test_others_review_but_only_the_owner_edits(
    pool: Pool, client: httpx.AsyncClient
) -> None:
    await as_user(pool, client, "alexander")
    await at_spec_approval(pool)
    await client.post("/logout", data={"csrf_token": ""})
    client.cookies.clear()
    csrf = await as_user(pool, client, "bob")
    page = (await client.get("/features/3/spec")).text
    assert (
        'action="/features/3/spec/decide"' in page and 'action="/features/3/spec/edit"' not in page
    )
    draft = await SpecDraftStore(pool).latest(REPO, 3)
    assert draft
    denied = await client.post(
        "/features/3/spec/edit",
        data={"csrf_token": csrf, "subject": content_hash(draft.markdown), "markdown": "x"},
    )
    assert denied.status_code == 403
    assert (
        await client.post(
            "/features/3/spec/decide",
            data={"csrf_token": "wrong", "verdict": "approve", "subject": "s"},
        )
    ).status_code == 403


# ---- the plan screen -------------------------------------------------------------------


async def test_plan_screen_graph_coverage_and_changes(
    pool: Pool, client: httpx.AsyncClient
) -> None:
    await as_user(pool, client, "alexander")
    feature, _, spec_draft = await at_spec_approval(pool)
    store = PlanDraftStore(pool)
    common = {"repo": REPO, "number": 3, "path": "specs/3-tags/plan.md", "spec_sha": "a" * 40,
              "base_sha": "b", "summary": "s", "attempts": 1, "cost_usd": 0,
              "transcripts": [], "valid": True, "issues": []}  # fmt: skip
    committed = await store.save(job_id=201, revision=1, markdown=render_plan(plan()), **common)
    t3 = task("T3", "apps/notes-cli", title="Document the flag", depends_on=["T2"])
    proposed = await store.save(job_id=202, revision=2, **common,
                                markdown=render_plan(plan(2, [*GOOD, t3])))  # fmt: skip
    await put(pool, feature, S.PLAN_APPROVAL,
              plan_draft={"id": proposed.id, "revision": 2, "path": proposed.path},
              plan_approved={"draft": committed.id, "revision": 1})  # fmt: skip
    page = (await client.get("/features/3/plan")).text
    assert "Plan rev 2" in page and '<svg class="graph"' in page
    assert "Against the committed plan (rev 1)" in page
    assert 'change-add">add</span>' in page and 'change-keep">keep</span>' in page
    assert "AC-1" in page and "T1, T2" in page
    assert 'action="/features/3/plan/decide"' in page
    assert "Plan →" in (await client.get(f"/features/3/spec?rev={spec_draft.id}")).text


# ---- the task screen -------------------------------------------------------------------


CORE = "packages/notes-core/src/core.py"


async def in_review(pool: Pool) -> Any:
    feature = await put(pool, await new_feature(pool, 3), S.IN_DELIVERY)
    tasks = TaskStore(pool)
    await tasks.record(REPO, 3, "T1", title="Core filter", state=T.READY, plan_revision=1)
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1
    t1 = await tasks.move(t1, T.IN_PROGRESS)
    t1 = await tasks.move(t1, T.IN_REVIEW, pr=30, branch="sf/task-3-t1", data={
        "head": "c1" * 20,
        "gate": {"sha": "c1" * 20, "approved": False, "title": "Waiting for 1 of 2 approvals",
                 "summary": "Waiting for: tech_owners ⏳ alexander", "waiting": ["tech_owners"]},
        "review": {"sha": "c1" * 20, "verdict": "approve", "blocking": 0, "findings": 1},
    })  # fmt: skip
    await SnapshotStore(pool).save(REPO, 30, "c1" * 20, files=[
        {"filename": CORE, "additions": 1, "deletions": 0,
         "patch": "@@ -1,2 +1,3 @@\n x = 1\n+y = 2\n z = 3"},
    ], checks=[{"name": "ci", "status": "completed", "conclusion": "success",
                "url": None}])  # fmt: skip
    return feature, t1


async def test_task_screen_diff_threads_and_decisions(
    pool: Pool, client: httpx.AsyncClient
) -> None:
    csrf = await as_user(pool, client, "alexander")
    await in_review(pool)
    item = Item(repo=REPO, gate="code", feature=3, task_key="T1")
    await ThreadStore(pool).comment(item, "**suggestion**: name y", subject="c1" * 20,
                                    author=None, anchor=f"{CORE}:2")  # fmt: skip
    page = (await client.get("/features/3/tasks/T1")).text
    assert "F-3/T1" in page and "Waiting for 1 of 2 approvals" in page
    assert "y = 2" in page and 'class="p-add"' in page and "code reviewer" in page
    assert f'id="{slug(CORE + ":2")}"' in page and "<strong>suggestion</strong>" in page
    assert "ci</span>" not in page and "ci: success" in page
    assert f'<option value="{CORE}:2">' in page
    assert (await client.get("/features/3/tasks/T9")).status_code == 404

    newer = await client.post(
        "/features/3/tasks/T1/decide",
        data={"csrf_token": csrf, "verdict": "approve", "subject": "old"},
    )
    assert newer.status_code == 409, newer.text
    ok = await client.post(
        "/features/3/tasks/T1/decide",
        data={"csrf_token": csrf, "verdict": "approve", "subject": "c1" * 20},
    )
    assert ok.status_code == 303
    [a] = await ApprovalStore(pool).for_item(item)
    assert (a.username, a.subject) == ("alexander", "c1" * 20)
    assert ("pr.review", {"repo": REPO, "number": 30}) in await jobs(pool)

    await client.post(
        "/features/3/tasks/T1/comment",
        data={"csrf_token": csrf, "body": "Use a constant", "anchor": f"{CORE}:2"},
    )
    threads = await ThreadStore(pool).open_threads(item)
    assert [t.root.body for t in threads] == ["**suggestion**: name y", "Use a constant"]
    assert threads[1].root.subject == "c1" * 20
    await client.post("/features/3/tasks/T1/resolve",
                      data={"csrf_token": csrf, "thread": threads[0].root.id})  # fmt: skip
    assert len(await ThreadStore(pool).open_threads(item)) == 1

    feature_page = (await client.get("/features/3")).text
    assert 'href="/features/3/tasks/T1"' in feature_page


async def test_inbox_links_reviews_to_the_screens(pool: Pool) -> None:
    from sf.accounts import UserStore
    from tests.test_web import PASSWORD

    users = UserStore(pool)
    alexander = await users.create("alexander", PASSWORD, is_admin=True)
    await in_review(pool)
    inbox = Inbox(FeatureStore(pool), TaskStore(pool), NoteStore(pool), users)
    [item] = await inbox.for_user(alexander)
    assert (item.kind, item.url, item.what) == ("review", "/features/3/tasks/T1",
                                                "T1 waits for your review")  # fmt: skip
    assert item.detail == "Waiting for 1 of 2 approvals"


async def test_an_approved_spec_shows_its_commit_until_it_is_in_main(
    pool: Pool, client: httpx.AsyncClient
) -> None:
    """After Approve the gate passes, and SF commits the spec through a PR on GitHub, which
    takes seconds: the screen says so instead of offering Approve again, and then says
    where the spec went."""
    await as_user(pool, client, "alexander")
    feature, _, second = await at_spec_approval(pool)
    subject = content_hash(second.markdown)
    gate = {"kind": "spec", "subject": subject, "approved": True, "title": "Approved",
            "summary": "feature_owner ✅ alexander"}  # fmt: skip
    feature = await put(pool, feature, S.SPEC_APPROVAL, gate=gate)
    page = (await client.get("/features/3/spec?queued=approve")).text
    assert "Committing it to main…" in page and "Approve v1" not in page
    assert "this page updates by itself" not in page  # no live updates without sf serve

    pr = {"number": 7, "url": "https://github.com/o/r/pull/7", "subject": subject}
    feature = await put(pool, feature, S.SPEC_APPROVAL, spec_pr=pr)
    page = (await client.get("/features/3/spec")).text
    assert 'through <a href="https://github.com/o/r/pull/7">PR #7</a>…' in page
    await put(pool, feature, S.SPEC_APPROVAL, spec_pr=pr | {"merge": "CI is running"})
    assert "not committed yet: CI is running" in (await client.get("/features/3/spec")).text

    await put(pool, feature, S.DECOMPOSING, gate=None, spec_approved={
        "pr": 7, "merge_sha": "6330d2b0fa8f", "approvers": ["alexander"], "draft": second.id,
    })  # fmt: skip
    page = (await client.get("/features/3/spec")).text
    assert "Approved by alexander and committed to main</strong> in PR #7" in page
    assert "<code>6330d2b</code>" in page and "isn't waiting for review" not in page


async def test_spec_and_plan_download_as_pdf(pool: Pool, client: httpx.AsyncClient) -> None:
    await as_user(pool, client, "alexander")
    _, first, second = await at_spec_approval(pool)
    page = (await client.get("/features/3/spec")).text
    assert f'href="/features/3/spec/pdf?rev={second.id}"' in page
    pdf = await client.get("/features/3/spec/pdf")
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF-")
    assert pdf.headers["content-disposition"] == 'attachment; filename="F-3-spec-v1.pdf"'
    older = await client.get(f"/features/3/spec/pdf?rev={first.id}")
    assert older.status_code == 200 and older.content != pdf.content
    assert (await client.get("/features/3/spec/pdf?rev=999")).status_code == 404
    assert (await client.get("/features/3/plan/pdf")).status_code == 404  # no plan yet
    assert (await client.get("/features/3/tasks/pdf")).status_code == 404
