from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from sf.events.log import JsonlEventLog, MemoryEventLog
from sf.events.models import EventKind
from sf.events.poller import PollState, RepoPoller, run_poller
from sf.github.client import GitHubClient, Page

REPO = "o/r"
T0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


def iso(minutes: int) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


class FakeGitHub:
    """Serves the current state of a repo with ETags, like the REST API does."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: list[dict[str, Any]] = []
        self.review_comments: list[dict[str, Any]] = []
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.sha = "sha0"
        self.check_runs: dict[str, list[dict[str, Any]]] = {}  # head sha → runs
        self.deployments: list[dict[str, Any]] = []  # newest first, with their "statuses"
        self.counted = 0
        self.not_modified = 0
        self.rate_limit = None

    # data helpers
    def issue(self, number: int, minutes: int, *, pr: bool = False, **fields: Any) -> None:
        item = self.issues.get(number) or {
            "id": 1000 + number,
            "number": number,
            "title": f"Issue {number}",
            "body": "",
            "state": "open",
            "labels": [],
            "user": {"login": "ameliohin"},
            "created_at": iso(minutes),
        }
        if pr:
            item.setdefault("pull_request", {"merged_at": None})
        if "labels" in fields:
            fields["labels"] = [{"name": n} for n in fields["labels"]]
        if "merged_at" in fields:
            item["pull_request"]["merged_at"] = fields.pop("merged_at")
        item.update(fields, updated_at=iso(minutes))
        self.issues[number] = item

    def comment(self, cid: int, number: int, minutes: int, body: str, created: int | None = None):
        self.comments = [c for c in self.comments if c["id"] != cid]
        self.comments.append(
            {
                "id": cid,
                "issue_url": f"https://api.github.com/repos/{REPO}/issues/{number}",
                "body": body,
                "user": {"login": "ameliohin"},
                "author_association": "OWNER",
                "created_at": iso(minutes if created is None else created),
                "updated_at": iso(minutes),
            }
        )

    # GitHubClient surface used by the poller
    async def get(
        self, url: str, *, params: dict[str, Any] | None = None, etag: str | None = None
    ) -> Page:
        data = self._route(url, params or {})
        tag = '"' + hashlib.sha1(json.dumps(data, sort_keys=True).encode()).hexdigest() + '"'
        if etag == tag:
            self.not_modified += 1
            return Page(status=304, etag=etag)
        self.counted += 1
        return Page(status=200, data=data, etag=tag)

    async def get_all(self, url: str, *, params: dict[str, Any] | None = None) -> list[Any]:
        return (await self.get(url, params=params)).data

    def _route(self, url: str, params: dict[str, Any]) -> Any:
        def newest(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return sorted(items, key=lambda i: i["updated_at"], reverse=True)

        base = f"/repos/{REPO}"
        if url == f"{base}/issues":
            items = list(self.issues.values())
            if params.get("state") == "open":
                items = [i for i in items if i["state"] == "open"]
            return newest(items)
        if url == f"{base}/issues/comments":
            return newest(self.comments)
        if url == f"{base}/pulls/comments":
            return newest(self.review_comments)
        if url == f"{base}/branches/main":
            return {
                "commit": {
                    "sha": self.sha,
                    "author": {"login": "ameliohin"},
                    "commit": {
                        "message": f"commit {self.sha}\n\nbody",
                        "committer": {"date": iso(0)},
                    },
                }
            }
        if url == f"{base}/pulls":
            return [
                {
                    "number": i["number"],
                    "head": {"sha": i.get("head_sha", "h0"), "ref": f"branch-{i['number']}"},
                    "base": {"ref": "main"},
                    "user": i["user"],
                    "updated_at": i["updated_at"],
                }
                for i in newest(list(self.issues.values()))
                if "pull_request" in i and i["state"] == "open"
            ]
        if url.startswith(f"{base}/pulls/") and url.endswith("/reviews"):
            return self.reviews.get(int(url.split("/")[-2]), [])
        if url.startswith(f"{base}/commits/") and url.endswith("/check-runs"):
            return {"check_runs": self.check_runs.get(url.split("/")[-2], [])}
        if url == f"{base}/deployments":
            return [{k: v for k, v in d.items() if k != "statuses"} for d in self.deployments]
        if url.startswith(f"{base}/deployments/") and url.endswith("/statuses"):
            dep_id = int(url.split("/")[-2])
            return next(d["statuses"] for d in self.deployments if d["id"] == dep_id)
        if url.startswith(f"{base}/deployments/"):
            dep = next(d for d in self.deployments if d["id"] == int(url.split("/")[-1]))
            return {k: v for k, v in dep.items() if k != "statuses"}
        raise AssertionError(f"unexpected GET {url}")


def make_poller(fake: FakeGitHub, now: datetime = T0 + timedelta(minutes=5)) -> RepoPoller:
    return RepoPoller(cast(GitHubClient, fake), PollState(repo=REPO), clock=lambda: now)


async def baseline(fake: FakeGitHub) -> RepoPoller:
    poller = make_poller(fake)
    assert await poller.poll_once() == []
    assert poller.state.baseline_at is not None
    return poller


def kinds(events: list[Any]) -> list[tuple[EventKind, int | None, str | None]]:
    return [(e.kind, e.number, e.payload.get("label") or e.payload.get("state")) for e in events]


async def test_baseline_emits_nothing_and_quiet_cycle_costs_nothing() -> None:
    fake = FakeGitHub()
    fake.issue(1, 0, labels=["sf:feature"])
    fake.issue(2, 1, pr=True)
    fake.comment(10, 1, 2, "hello")
    poller = await baseline(fake)
    assert poller.state.open_prs() == [2]

    counted = fake.counted
    assert await poller.poll_once() == []
    assert fake.counted == counted  # every probe answered 304
    # issues, 2 comment probes, branch, pulls, PR 2's reviews and check runs, deployments
    assert fake.not_modified == 8


async def test_labels_comments_and_new_issue() -> None:
    fake = FakeGitHub()
    fake.issue(1, 0)
    poller = await baseline(fake)

    fake.issue(1, 10, labels=["sf:feature"])
    fake.issue(3, 11, labels=["bug"])
    fake.comment(20, 1, 12, "/sf ping")
    events = await poller.poll_once()
    assert kinds(events) == [
        (EventKind.LABEL_ADDED, 1, "sf:feature"),
        (EventKind.ISSUE_OPENED, 3, None),
        (EventKind.LABEL_ADDED, 3, "bug"),
        (EventKind.COMMENT_CREATED, 1, None),
    ]
    comment = events[-1]
    assert comment.payload["body"] == "/sf ping" and comment.actor == "ameliohin"

    fake.issue(1, 20, labels=[], title="Renamed")
    fake.comment(20, 1, 21, "/sf ping again", created=12)
    assert kinds(await poller.poll_once()) == [
        (EventKind.LABEL_REMOVED, 1, "sf:feature"),
        (EventKind.ISSUE_EDITED, 1, None),
        (EventKind.COMMENT_EDITED, 1, None),
    ]


async def test_pr_reviews_merge_and_push() -> None:
    fake = FakeGitHub()
    fake.issue(5, 0, pr=True)
    fake.reviews[5] = [{"id": 1, "state": "COMMENTED", "user": {"login": "x"}}]
    poller = await baseline(fake)

    fake.reviews[5] = [
        {"id": 1, "state": "COMMENTED", "user": {"login": "x"}},
        {"id": 2, "state": "PENDING", "user": {"login": "y"}},
        {
            "id": 3,
            "state": "APPROVED",
            "user": {"login": "ameliohin"},
            "commit_id": "abc",
            "submitted_at": iso(30),
        },
    ]
    events = await poller.poll_once()
    assert kinds(events) == [(EventKind.REVIEW_SUBMITTED, 5, "approved")]
    assert events[0].actor == "ameliohin" and events[0].payload["commit_id"] == "abc"

    fake.issue(5, 40, state="closed", merged_at=iso(40))
    fake.sha = "sha1"
    events = await poller.poll_once()
    assert kinds(events) == [(EventKind.PR_MERGED, 5, None), (EventKind.PUSH, None, None)]
    assert events[1].payload == {
        "branch": "main",
        "before": "sha0",
        "after": "sha1",
        "message": "commit sha1",
    }
    assert poller.state.open_prs() == [] and 5 not in poller.state.reviews


async def test_review_that_lands_with_the_merge_is_not_lost() -> None:
    # Approve → GitHub auto-merges within seconds: both show up in one cycle.
    fake = FakeGitHub()
    fake.issue(5, 0, pr=True)
    fake.reviews[5] = []
    poller = await baseline(fake)

    fake.reviews[5] = [
        {"id": 9, "state": "APPROVED", "user": {"login": "ameliohin"}, "commit_id": "abc"}
    ]
    fake.issue(5, 40, state="closed", merged_at=iso(40))
    events = await poller.poll_once()
    assert kinds(events) == [
        (EventKind.REVIEW_SUBMITTED, 5, "approved"),
        (EventKind.PR_MERGED, 5, None),
    ]
    assert 5 not in poller.state.reviews


async def test_old_issue_first_seen_after_baseline_is_an_update() -> None:
    fake = FakeGitHub()
    fake.issue(7, -600, state="closed")
    poller = make_poller(fake)
    fake.issues.clear()  # not visible during the baseline (closed and old)
    await poller.poll_once()
    fake.issue(7, -600, state="closed")
    fake.issue(7, 50, state="open", labels=["sf:feature"])
    assert kinds(await poller.poll_once()) == [(EventKind.ISSUE_UPDATED, 7, "open")]


async def test_state_and_log_survive_restart(tmp_path: Path) -> None:
    fake = FakeGitHub()
    fake.issue(1, 0)
    state_path, log_path = tmp_path / "state.json", tmp_path / "events.jsonl"
    poller = await baseline(fake)
    poller.state.save(state_path)

    fake.comment(30, 1, 10, "/sf ping")
    restored = RepoPoller(cast(GitHubClient, fake), PollState.load(state_path, REPO))
    event_log = JsonlEventLog(log_path)
    await run_poller(restored, event_log, active_interval_s=1, idle_interval_s=1, once=True)
    assert [e.kind for e in event_log.events] == [EventKind.COMMENT_CREATED]

    # the same events seen again are dropped by id
    again = JsonlEventLog(log_path)
    assert await again.append(event_log.events) == []


async def test_memory_log_dedupes() -> None:
    fake = FakeGitHub()
    fake.issue(1, 0)
    poller = await baseline(fake)
    fake.comment(40, 1, 10, "hi")
    events = await poller.poll_once()
    log = MemoryEventLog()
    assert len(await log.append(events)) == 1
    assert await log.append(events) == []


async def test_items_at_the_watermark_are_not_emitted_again() -> None:
    fake = FakeGitHub()
    fake.issue(1, 0)
    fake.comment(10, 1, 2, "old, seen by the baseline")
    poller = await baseline(fake)

    fake.comment(11, 1, 2, "same second as the watermark, but new")
    events = await poller.poll_once()
    assert [e.payload["comment_id"] for e in events] == [11]

    fake.comment(12, 1, 3, "later")
    events = await poller.poll_once()
    assert [e.payload["comment_id"] for e in events] == [12]
    assert poller.state.edges["issue_comments"] == [f"12@{iso(3)}"]


async def test_network_errors_fail_the_cycle_not_the_loop(monkeypatch: Any) -> None:
    import asyncio

    import httpx

    import sf.events.poller as poller_mod

    fake = FakeGitHub()
    fake.issue(1, 0)
    poller = await baseline(fake)
    fake.comment(50, 1, 10, "/sf ping")

    real_get, outages = fake.get, [2]

    async def flaky_get(url: str, **kw: Any) -> Page:
        if outages[0]:
            outages[0] -= 1
            raise httpx.ConnectTimeout("timed out")
        return await real_get(url, **kw)

    monkeypatch.setattr(fake, "get", flaky_get)
    waits: list[float] = []
    real_wait_for = asyncio.wait_for

    async def record_wait(aw: Any, timeout: float) -> Any:
        waits.append(timeout)
        return await real_wait_for(aw, timeout=0)

    monkeypatch.setattr(poller_mod.asyncio, "wait_for", record_wait)
    stop, log, cycles = asyncio.Event(), MemoryEventLog(), [0]

    async def after_cycle() -> None:
        cycles[0] += 1
        if cycles[0] == 3:
            stop.set()

    await run_poller(
        poller, log, active_interval_s=1, idle_interval_s=10, after_cycle=after_cycle, stop=stop
    )
    assert waits == [10, 20, 1]  # backoff doubles while failing, resets on success
    assert [e.kind for e in log.events] == [EventKind.COMMENT_CREATED]  # third cycle recovered


async def test_a_cycle_that_fails_halfway_loses_nothing(monkeypatch: Any) -> None:
    import httpx

    fake = FakeGitHub()
    fake.issue(1, 0)
    poller = await baseline(fake)
    fake.issue(1, 60, title="Renamed")
    fake.comment(60, 1, 61, "/sf ping")

    real_get, failed = fake.get, []

    async def comments_time_out_once(url: str, **kw: Any) -> Page:
        if url.endswith("/issues/comments") and not failed:
            failed.append(url)
            raise httpx.ReadTimeout("timed out")
        return await real_get(url, **kw)

    monkeypatch.setattr(fake, "get", comments_time_out_once)
    log = MemoryEventLog()
    await run_poller(poller, log, active_interval_s=1, idle_interval_s=1, once=True)
    assert failed and log.events == []  # the issue probe had succeeded, but nothing stuck

    await run_poller(poller, log, active_interval_s=1, idle_interval_s=1, once=True)
    assert {e.kind for e in log.events} == {EventKind.ISSUE_EDITED, EventKind.COMMENT_CREATED}


async def test_pushes_to_open_prs_are_seen_by_their_head_commit() -> None:
    fake = FakeGitHub()
    fake.issue(5, 0, pr=True, head_sha="a1")
    poller = await baseline(fake)  # an existing PR's head is recorded, not reported
    assert await poller.poll_once() == []

    fake.issues[5]["head_sha"] = "b2"  # a push: only updated_at changes on the issue
    fake.issue(5, 30)
    events = [e for e in await poller.poll_once() if e.kind == EventKind.PR_SYNCHRONIZED]
    assert [(e.number, e.payload["head_sha"], e.payload["before"]) for e in events] == [
        (5, "b2", "a1")
    ]

    fake.issue(6, 40, pr=True, head_sha="c3")  # a new PR gets one too
    new = await poller.poll_once()
    assert (EventKind.PR_OPENED, 6) in [(e.kind, e.number) for e in new]
    assert [e.payload["head_sha"] for e in new if e.kind == EventKind.PR_SYNCHRONIZED] == ["c3"]
    assert await poller.poll_once() == []  # quiet again


def run(name: str, status: str = "completed", conclusion: str | None = "success") -> dict[str, Any]:
    return {"id": hash(name) % 1000, "name": name, "status": status, "conclusion": conclusion,
            "completed_at": iso(50)}  # fmt: skip


async def test_ci_outcome_on_a_pr_head_is_reported_once() -> None:
    fake = FakeGitHub()
    fake.issue(5, 0, pr=True, head_sha="a1")
    fake.check_runs["a1"] = [run("ci", "in_progress", None), run("sf/validate")]
    poller = await baseline(fake)
    assert await poller.poll_once() == []  # still running; our own checks don't count

    fake.check_runs["a1"] = [run("ci", conclusion="failure"), run("lint"), run("sf/validate")]
    events = await poller.poll_once()
    assert [(e.kind, e.number, e.payload["state"], e.payload["head_sha"]) for e in events] == [
        (EventKind.CHECKS_COMPLETED, 5, "failure", "a1")
    ]
    assert [f["name"] for f in events[0].payload["failed"]] == ["ci"]
    assert await poller.poll_once() == []  # once per head commit

    fake.issues[5]["head_sha"] = "b2"  # the fix is pushed; CI passes on it
    fake.issue(5, 30)
    fake.check_runs["b2"] = [run("ci"), run("lint", conclusion="cancelled")]
    kinds = [(e.kind, e.payload.get("state")) for e in await poller.poll_once()]
    assert (EventKind.CHECKS_COMPLETED, "success") in kinds


def deploy(dep_id: int, *states: str) -> dict[str, Any]:
    statuses = [{"state": st, "created_at": iso(60), "environment_url": "https://stg.test"}
                for st in reversed(states)]  # fmt: skip
    return {"id": dep_id, "sha": f"m{dep_id}", "environment": "staging",
            "creator": {"login": "github-actions[bot]"}, "statuses": statuses}  # fmt: skip


async def test_finished_deployments_are_reported_once() -> None:
    fake = FakeGitHub()
    fake.deployments = [deploy(1, "success")]  # old: recorded by the baseline, not replayed
    poller = await baseline(fake)
    assert poller.state.deployments == {1: "success"}

    fake.deployments.insert(0, deploy(2, "queued"))
    assert await poller.poll_once() == []  # running: no event yet
    fake.deployments[0] = deploy(2, "queued", "in_progress", "success")
    events = await poller.poll_once()
    assert [(e.kind, e.payload["deployment"], e.payload["environment"], e.payload["sha"],
             e.payload["state"], e.payload["url"]) for e in events] == [
        (EventKind.DEPLOYMENT_FINISHED, 2, "staging", "m2", "success", "https://stg.test")
    ]  # fmt: skip
    assert events[0].actor == "github-actions[bot]"
    assert await poller.poll_once() == []  # once

    fake.deployments.insert(0, deploy(3, "failure"))  # finished within one cycle
    assert [e.payload["state"] for e in await poller.poll_once()] == ["failure"]
    fake.deployments = fake.deployments[:1]  # older ones fall off the list: forgotten
    await poller.poll_once()
    assert poller.state.deployments == {3: "failure"}


async def test_a_state_file_from_before_deployments_does_not_replay_them() -> None:
    fake = FakeGitHub()
    poller = await baseline(fake)
    poller.state.deployments = None  # as loaded from an older state file
    fake.deployments = [deploy(1, "success")]
    assert await poller.poll_once() == []
    assert poller.state.deployments == {1: "success"}
