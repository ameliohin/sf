"""GitHub reduced to code (roadmap 3.7-3.8): people's pull requests through the code gate,
the watch on main for foreign commits, how main is protected, the admin page, and
`sf doctor`."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

import httpx

from sf.accounts import TeamStore, UserStore
from sf.db import Pool
from sf.doctor import permission_checks, repo_checks, summary
from sf.gate.keeper import Gatekeeper
from sf.gate.store import AccountDirectory, ApprovalStore, MergeLog, SnapshotStore
from sf.gate.watch import (
    ForeignCommitStore,
    MainWatch,
    Protected,
    StatusStore,
    main_protection,
    ruleset_problems,
)
from sf.github.repo import Repo
from sf.jobs.queue import Job, JobStatus
from sf.orchestrator.feature import FeatureStore
from sf.orchestrator.inbox import Inbox
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.pulls import PullFlow, PullStore, packages_of
from sf.orchestrator.tasks import TaskStore
from tests.test_feature_actions import as_user, client, jobs
from tests.test_gate import FakeRepo

__all__ = ["client"]
REPO = "o/r"
GOOD_RULES = [
    {"type": "pull_request", "parameters": {"required_approving_review_count": 0}},
    {"type": "required_status_checks", "parameters": {"required_status_checks": [
        {"context": "sf/gate"}, {"context": "ci"}]}},
    {"type": "non_fast_forward"}, {"type": "deletion"},
]  # fmt: skip


def job(kind: str, **payload: Any) -> Job:
    now = datetime.now(UTC)
    return Job(id=1, kind=kind, key=None, status=JobStatus.RUNNING, priority=0, attempts=1,
               max_attempts=3, run_after=now, locked_by="w", locked_until=None,
               last_error=None, result=None, created_at=now, finished_at=None,
               payload=payload)  # fmt: skip


class MainRepo(FakeRepo):
    """FakeRepo, plus what the watch, the doctor and people's PRs read."""

    def __init__(self) -> None:
        super().__init__()
        self.rules: list[dict[str, Any]] = list(GOOD_RULES)
        self.commits: list[dict[str, Any]] = []
        self.files: list[dict[str, Any]] = [
            {
                "filename": "apps/web/x.ts",
                "additions": 2,
                "deletions": 0,
                "patch": "@@ -0,0 +1 @@\n+x",
            }
        ]
        self.runs: list[dict[str, Any]] = [
            {"name": "ci", "status": "completed", "conclusion": "success"}
        ]
        self.repo = REPO

    async def branch_rules(self, branch: str) -> list[dict[str, Any]]:
        return self.rules

    async def compare(self, base: str, head: str) -> list[dict[str, Any]]:
        return self.commits

    async def commit(self, sha: str) -> dict[str, Any]:
        return next(c for c in self.commits if c["sha"] == sha)

    async def pull_files(self, number: int) -> list[dict[str, Any]]:
        return self.files

    async def all_check_runs(self, sha: str) -> list[dict[str, Any]]:
        return self.runs

    def pr(self) -> dict[str, Any]:
        return super().pr() | {"title": "Fix the header", "user": {"login": "dana-gh"},
                               "html_url": "https://github.com/o/r/pull/20"}  # fmt: skip


def commit(sha: str, message: str = "hotfix", login: str = "someone") -> dict[str, Any]:
    return {"sha": sha, "commit": {"message": f"{message}\n\nbody"}, "author": {"login": login}}


# ---- how main is protected -------------------------------------------------------------


def test_protection_mode_and_ruleset_problems() -> None:
    assert main_protection(None) == "ruleset"
    assert main_protection("main_protection: unprotected\n") == "unprotected"
    assert main_protection("main_protection: [oops") == "ruleset"
    assert ruleset_problems(GOOD_RULES) == []
    assert ruleset_problems([]) == [
        "pull requests aren't required", "the status check `sf/gate` isn't required",
        "no CI check is required", "force pushes aren't blocked",
        "deleting the branch isn't blocked",
    ]  # fmt: skip
    reviews = [{"type": "pull_request", "parameters": {"required_approving_review_count": 1}}]
    assert "set required approvals to 0" in ruleset_problems(reviews + GOOD_RULES[1:])[0]


async def test_the_watch_finds_foreign_commits_and_guards_merges(pool: Pool) -> None:
    fake, merges, foreign = MainRepo(), MergeLog(pool), ForeignCommitStore(pool)
    statuses = StatusStore(pool)
    watch = MainWatch(lambda r: cast(Repo, fake), merges, foreign, grace_s=0,
                      statuses=statuses)  # fmt: skip
    assert await watch.guard(REPO) is None
    stored = await statuses.get(REPO)
    assert stored and stored.mode == "ruleset" and stored.problems == []

    await merges.record(REPO, 20, kind="task", head_sha="h", merge_sha="ours", approvers=[],
                        gate="", feature=3, task_key="T1")  # fmt: skip
    fake.commits = [commit("ours"), commit("theirs" + "0" * 34)]
    result = await watch.watch(job("main.watch", repo=REPO, before="a", after="b"))
    assert result == {"commits": 2, "foreign": ["theirs" + "0" * 34]}
    assert await watch.watch(job("main.watch", repo=REPO, before="a", after="b"))  # no dupe
    [found] = await foreign.unacknowledged(REPO)
    assert found.message == "hotfix" and found.author == "someone"
    assert (await watch.guard(REPO) or "").startswith("1 foreign commit on main")

    assert await foreign.acknowledge(REPO, found.sha, by="alexander")
    assert await watch.guard(REPO) is None

    fake.rules = GOOD_RULES[:2]  # someone relaxed the ruleset
    await watch.protection_job(job("main.protection", repo=REPO))
    assert "force pushes aren't blocked" in (await watch.guard(REPO) or "")
    fake.main[".factory/config.yaml"] = "main_protection: unprotected\n"
    status = await watch.protection(REPO)
    assert status.mode == "unprotected" and await watch.guard(REPO) is None


# ---- people's pull requests ------------------------------------------------------------


def test_packages_of() -> None:
    files = [
        {"filename": "apps/web/src/a.ts"},
        {"filename": "README.md"},
        {"filename": "packages/core/x.py", "previous_filename": "libs/core/x.py"},
    ]
    assert packages_of(files) == [".", "apps/web", "libs/core", "packages/core"]
    assert packages_of([]) == ["."]


async def people(pool: Pool) -> None:
    users = UserStore(pool)
    await users.create("alexander", "correct horse battery", is_admin=True)
    await users.create("dana", "correct horse battery")
    await users.set_github("dana", "dana-gh")
    teams = TeamStore(pool)
    await teams.create("web")  # apps/** belongs to team:web in the test policy
    for name in ("alexander", "dana"):
        await teams.add("web", name)


def pull_flow(pool: Pool, fake: MainRepo, guard: Any = None) -> PullFlow:

    def directory() -> AccountDirectory:
        return AccountDirectory(UserStore(pool), TeamStore(pool))

    keeper = Gatekeeper(lambda r: cast(Repo, fake), ApprovalStore(pool), MergeLog(pool),
                        directory=directory, guard=guard)  # fmt: skip
    return PullFlow(PullStore(pool), lambda r: cast(Repo, fake), keeper, SnapshotStore(pool),
                    directory, ui_url="https://sf.test")  # fmt: skip


async def test_a_persons_pull_request_needs_a_human_then_sf_merges(pool: Pool) -> None:
    await people(pool)
    fake = MainRepo()
    fake.branch_name, fake.opened, fake.number, fake.head = "dana/fix", 1, 20, "c5"
    flow, pulls = pull_flow(pool, fake), PullStore(pool)

    result = await flow.review(job("pr.review", repo=REPO, number=20))
    assert "merged" not in result and fake.merges == []
    pull = await pulls.get(REPO, 20)
    assert pull and pull.author == "dana-gh" and pull.state == "open"
    gate = pull.data["gate"]
    assert gate["sha"] == "c5" and not gate["approved"]
    # Only the owner of apps/** other than the author: dana wrote it, so alexander.
    assert gate["waiting_people"] == ["alexander"]
    assert fake.checks["c5"]["conclusion"] is None  # sf/gate is pending on GitHub
    snapshot = await SnapshotStore(pool).get(REPO, 20, "c5")
    assert snapshot and snapshot.files[0]["filename"] == "apps/web/x.ts"

    # the author's own approval doesn't count
    await ApprovalStore(pool).record(pull.item, subject="c5", username="dana", verdict="approve")
    assert "merged" not in await flow.review(job("pr.review", repo=REPO, number=20))

    await ApprovalStore(pool).record(pull.item, subject="c5", username="alexander",
                                     verdict="approve")  # fmt: skip
    fake.runs = [{"name": "ci", "status": "in_progress", "conclusion": None}]
    assert (await flow.review(job("pr.review", repo=REPO, number=20)))["waiting"] == "CI pending"
    fake.runs[0] |= {"status": "completed", "conclusion": "success"}
    result = await flow.review(job("pr.review", repo=REPO, number=20))
    assert result["merged"] == FakeRepo.merge_sha(1) and fake.merges == ["c5"]
    pull = await pulls.get(REPO, 20)
    assert pull and pull.state == "merged"
    logged = await MergeLog(pool).by_merge_sha(REPO, FakeRepo.merge_sha(1))
    assert logged and logged.kind == "pull" and logged.approvers == ["alexander"]
    assert await flow.closed(job("pr.closed", repo=REPO, number=20, merged=True)) == {
        "ignored": "already merged"}  # fmt: skip


class OwnPull(MainRepo):
    def pr(self) -> dict[str, Any]:
        return super().pr() | {"user": {"login": "alexander-gh"}}


async def test_solo_mode_lets_the_only_owner_approve_their_own_pull_request(pool: Pool) -> None:
    await people(pool)
    await UserStore(pool).set_github("alexander", "alexander-gh")
    fake = OwnPull()
    fake.branch_name, fake.opened, fake.number, fake.head = "alexander/docs", 1, 21, "d1"
    fake.files = [{"filename": "README.md", "additions": 1, "deletions": 0}]  # "*": alexander
    flow, pulls = pull_flow(pool, fake), PullStore(pool)

    await flow.review(job("pr.review", repo=REPO, number=21))
    pull = await pulls.get(REPO, 21)
    assert pull and pull.data["gate"]["waiting_people"] == ["alexander"]
    assert "alexander may approve their own change" in fake.checks["d1"]["summary"]

    await ApprovalStore(pool).record(pull.item, subject="d1", username="alexander",
                                     verdict="approve")  # fmt: skip
    result = await flow.review(job("pr.review", repo=REPO, number=21))
    assert result["merged"] and fake.merges == ["d1"]

    # Under apps/** Dana holds the role too, so there the author still can't approve.
    fake = OwnPull()
    fake.branch_name, fake.opened, fake.number, fake.head = "alexander/web", 1, 22, "d2"
    flow = pull_flow(pool, fake)
    await flow.review(job("pr.review", repo=REPO, number=22))
    pull = await pulls.get(REPO, 22)
    assert pull and pull.data["gate"]["waiting_people"] == ["dana"]
    await ApprovalStore(pool).record(pull.item, subject="d2", username="alexander",
                                     verdict="approve")  # fmt: skip
    assert "merged" not in await flow.review(job("pr.review", repo=REPO, number=22))


async def test_a_guard_holds_a_persons_merge(pool: Pool) -> None:
    await people(pool)
    fake = MainRepo()
    fake.branch_name, fake.opened, fake.number, fake.head = "dana/fix", 1, 20, "c5"

    async def held(repo: str) -> str | None:
        return "1 foreign commit on main"

    flow = pull_flow(pool, fake, guard=held)
    await flow.review(job("pr.review", repo=REPO, number=20))
    pull = await PullStore(pool).get(REPO, 20)
    assert pull
    await ApprovalStore(pool).record(pull.item, subject="c5", username="alexander",
                                     verdict="approve")  # fmt: skip
    result = await flow.review(job("pr.review", repo=REPO, number=20))
    assert result["waiting"] == "1 foreign commit on main" and fake.merges == []
    fake.state = "closed"
    assert await flow.review(job("pr.review", repo=REPO, number=20)) == {"ignored": "closed"}
    assert await flow.closed(job("pr.closed", repo=REPO, number=20)) == {"state": "closed"}


# ---- the screens -----------------------------------------------------------------------


async def seen_pull(pool: Pool, *, waiting: list[str]) -> None:
    pulls = PullStore(pool)
    pull = await pulls.upsert(REPO, {
        "number": 20, "title": "Fix the header", "user": {"login": "dana-gh"},
        "html_url": "https://github.com/o/r/pull/20", "head": {"sha": "c5", "ref": "dana/fix"},
    })  # fmt: skip
    await pulls.update(
        pull,
        gate={
            "sha": "c5",
            "approved": False,
            "title": "Waiting for 1 of 1 approvals",
            "summary": "Waiting for: tech_owners",
            "waiting": ["tech_owners"],
            "waiting_people": waiting,
        },
    )
    await SnapshotStore(pool).save(REPO, 20, "c5", files=[
        {"filename": "apps/web/x.ts", "additions": 1, "deletions": 0,
         "patch": "@@ -0,0 +1 @@\n+const x = 1"}], checks=[])  # fmt: skip


async def test_pull_request_screens(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await as_user(pool, client, "alexander")
    await seen_pull(pool, waiting=["alexander"])
    listing = (await client.get("/pulls")).text
    assert 'href="/pulls/o/r/20"' in listing and "Waiting for 1 of 1 approvals" in listing
    page = (await client.get("/pulls/o/r/20")).text
    assert "Fix the header" in page and "const x = 1" in page
    assert 'action="/pulls/o/r/20/decide"' in page and 'value="c5"' in page
    assert (await client.get("/pulls/o/r/21")).status_code == 404
    # A link from before 3.11, with no repo, still finds the only #20.
    old = await client.get("/pulls/20")
    assert old.status_code == 308 and old.headers["location"] == "/pulls/o/r/20"
    assert (await client.get("/pulls/21")).status_code == 404

    stale = await client.post("/pulls/o/r/20/decide", data={"csrf_token": csrf,
                              "verdict": "approve", "subject": "old"})  # fmt: skip
    assert stale.status_code == 409
    ok = await client.post("/pulls/o/r/20/decide", data={"csrf_token": csrf, "verdict": "approve",
                                                     "subject": "c5"})  # fmt: skip
    assert ok.status_code == 303 and ok.headers["location"] == "/pulls/o/r/20?queued=approve"
    assert await jobs(pool) == [("pr.review", {"repo": REPO, "number": 20})]
    [said] = await ApprovalStore(pool).for_item(
        (await PullStore(pool).get(REPO, 20)).item  # type: ignore[union-attr]
    )
    assert said.username == "alexander" and said.subject == "c5"
    comment = await client.post("/pulls/o/r/20/comment", data={"csrf_token": csrf,
                                "body": "nit", "anchor": "apps/web/x.ts:1"})  # fmt: skip
    assert comment.status_code == 303
    assert "nit" in (await client.get("/pulls/o/r/20")).text

    inbox = (await client.get("/")).text
    assert "Pull request waits for your review" in inbox and 'href="/pulls/o/r/20"' in inbox


async def test_the_admin_page_and_foreign_commits(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await as_user(pool, client, "alexander", admin=True)
    foreign = ForeignCommitStore(pool)
    sha = "f" * 40
    await foreign.record(REPO, sha, message="hotfix", author="someone")
    await StatusStore(pool).save(REPO, Protected(mode="unprotected"))
    inbox = (await client.get("/")).text
    assert "Foreign commit on main" in inbox and "fffffff hotfix" in inbox
    page = (await client.get("/admin")).text
    assert "Unprotected" in page and "hotfix" in page
    assert f'action="/admin/foreign/{sha}/acknowledge"' in page
    done = await client.post(f"/admin/foreign/{sha}/acknowledge", data={"csrf_token": csrf})
    assert done.status_code == 303 and await foreign.unacknowledged() == []
    assert "acknowledged by alexander" in (await client.get("/admin")).text
    again = await client.post(f"/admin/foreign/{sha}/acknowledge", data={"csrf_token": csrf})
    assert again.status_code == 404
    assert "Foreign commit" not in (await client.get("/")).text


async def test_only_admins_see_the_admin_page(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await as_user(pool, client, "dana")
    await ForeignCommitStore(pool).record(REPO, "f" * 40, message="hotfix", author=None)
    assert (await client.get("/admin")).status_code == 403
    denied = await client.post(f"/admin/foreign/{'f' * 40}/acknowledge",
                               data={"csrf_token": csrf})  # fmt: skip
    assert denied.status_code == 403
    home = (await client.get("/")).text
    assert 'href="/admin"' not in home and "Foreign commit" not in home


async def test_a_broken_ruleset_reaches_the_admins_inbox(pool: Pool) -> None:
    users = UserStore(pool)
    await users.create("alexander", "correct horse battery", is_admin=True)
    admin = await users.get("alexander")
    assert admin
    statuses = StatusStore(pool)
    inbox = Inbox(FeatureStore(pool), TaskStore(pool), NoteStore(pool), users,
                  statuses=statuses)  # fmt: skip
    assert await inbox.for_user(admin) == []
    await statuses.save(REPO, Protected(mode="ruleset", problems=["force pushes aren't blocked"]))
    [item] = await inbox.for_user(admin)
    assert item.kind == "admin" and item.ref == "main" and "force pushes" in item.detail


# ---- sf doctor -------------------------------------------------------------------------


def test_permission_checks() -> None:
    full = {"contents": "write", "pull_requests": "write", "checks": "write",
            "actions": "read", "deployments": "read", "metadata": "read"}  # fmt: skip
    assert [c.status for c in permission_checks(full)] == ["ok"]
    [lack, extra] = permission_checks(full | {"checks": "read", "issues": "write"})
    assert lack.status == "fail" and "checks: write" in lack.text and extra.status == "warn"


async def test_repo_checks(pool: Pool) -> None:
    fake = MainRepo()
    watch = MainWatch(lambda r: cast(Repo, fake), MergeLog(pool), ForeignCommitStore(pool))
    checks = await repo_checks(pool, cast(Repo, fake), watch)
    text, code = summary(checks)
    assert code == 1 and "no active factory user is a factory_admin" in text
    await UserStore(pool).create("alexander", "correct horse battery", is_admin=True)
    text, code = summary(await repo_checks(pool, cast(Repo, fake), watch))
    assert code == 0 and "main is protected by a ruleset" in text and text.endswith("ready")

    fake.rules = []
    await ForeignCommitStore(pool).record(REPO, "f" * 40, message="x", author=None)
    text, code = summary(await repo_checks(pool, cast(Repo, fake), watch))
    assert code == 1 and "main isn't protected as required" in text
    assert "1 foreign commit(s) on main (fffffff)" in text and "2 problem(s) to fix" in text
