"""Polling event source (ARCHITECTURE.md §8.5).

Each cycle:

1. **Change detection.** Probes ask for the most recently updated issues, comments
   and review comments, and for the main branch, sending the last ETag. A `304`
   costs nothing. When a probe changed, pages are read until the watermark (the
   newest `updated_at` already processed).
2. **Details.** Reviews and check runs of open PRs, also with ETags.
3. **Diff.** Responses are compared with the snapshot in `PollState`; differences
   become `Event`s.

The first cycle only records a baseline and emits nothing: the orchestrator is
level-triggered and the reconciler reads current state, so history isn't replayed.
Items updated in the same second as the watermark are re-read; `edges` remembers
which of them were already processed, so they aren't emitted twice. The event log
also drops repeats by id.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from sf.events.log import EventLog
from sf.events.models import Event, EventKind
from sf.github.client import GitHubClient
from sf.github.errors import GitHubError

log = logging.getLogger(__name__)

MAX_BACKOFF_S = 300.0  # cap on the wait after repeated failed cycles

_SORTED = {"sort": "updated", "direction": "desc"}
PROBES: dict[str, tuple[str, dict[str, str]]] = {
    "issues": ("/repos/{repo}/issues", {"state": "all", **_SORTED}),
    "issue_comments": ("/repos/{repo}/issues/comments", _SORTED),
    "review_comments": ("/repos/{repo}/pulls/comments", _SORTED),
}
ACTIVE_WINDOW = timedelta(minutes=5)
OWN_CHECKS = "sf/"  # the factory's own check runs (sf/validate, sf/approvals, sf/review)
FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
DEPLOYS_WATCHED = 30  # the newest deployments whose statuses are followed
DEPLOY_FINAL = frozenset({"success", "failure", "error"})


class IssueSnapshot(BaseModel):
    is_pr: bool
    state: str
    merged: bool = False
    labels: list[str] = Field(default_factory=list)
    content_hash: str = ""
    updated_at: datetime


class PollState(BaseModel):
    repo: str
    branch: str = "main"
    baseline_at: datetime | None = None
    etags: dict[str, str] = Field(default_factory=dict)
    watermarks: dict[str, datetime] = Field(default_factory=dict)
    edges: dict[str, list[str]] = Field(default_factory=dict)  # "id@updated_at" at the mark
    issues: dict[int, IssueSnapshot] = Field(default_factory=dict)
    branch_sha: str | None = None
    reviews: dict[int, list[int]] = Field(default_factory=dict)  # open PR → seen review ids
    pr_heads: dict[int, str] = Field(default_factory=dict)  # open PR → head commit
    checks: dict[int, str] = Field(default_factory=dict)  # open PR → "sha:conclusion" emitted
    # Recent deployment → its latest status ("" none yet). None: not recorded yet, so the
    # first look (the baseline, or an older state file) records without emitting.
    deployments: dict[int, str] | None = None
    last_event_at: datetime | None = None

    @classmethod
    def load(cls, path: Path, repo: str, branch: str = "main") -> PollState:
        if path.exists():
            state = cls.model_validate_json(path.read_text(encoding="utf-8"))
            if state.repo == repo and state.branch == branch:
                return state
        return cls(repo=repo, branch=branch)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(self.model_dump_json(indent=1), encoding="utf-8")
        tmp.replace(path)

    def open_prs(self) -> list[int]:
        return sorted(n for n, s in self.issues.items() if s.is_pr and s.state == "open")


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _edge_key(item: dict[str, Any]) -> str:
    return f"{item['id']}@{item['updated_at']}"


def _login(obj: dict[str, Any] | None) -> str | None:
    return obj.get("login") if obj else None


def _snapshot(item: dict[str, Any]) -> IssueSnapshot:
    pr = item.get("pull_request")
    content = f"{item.get('title', '')}\0{item.get('body') or ''}"
    return IssueSnapshot(
        is_pr=pr is not None,
        state=item["state"],
        merged=bool(pr and pr.get("merged_at")),
        labels=sorted(label["name"] for label in item.get("labels", [])),
        content_hash=hashlib.sha256(content.encode()).hexdigest()[:16],
        updated_at=_ts(item["updated_at"]) or datetime.now(UTC),
    )


class RepoPoller:
    def __init__(
        self,
        gh: GitHubClient,
        state: PollState,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.gh = gh
        self.state = state
        self.repo = state.repo
        self._clock = clock

    # ---- cycle -----------------------------------------------------------------

    async def poll_once(self) -> list[Event]:
        if self.state.baseline_at is None:
            await self._baseline()
            return []
        events: list[Event] = []
        events += await self._poll_issues()
        events += await self._poll_comments("issue_comments")
        events += await self._poll_comments("review_comments")
        events += await self._poll_branch()
        events += await self._poll_pulls()
        events += await self._poll_reviews()
        events += await self._poll_checks()
        events += await self._poll_deployments()
        if events:
            self.state.last_event_at = self._clock()
        return events

    def is_active(self) -> bool:
        """Poll at the short interval while PRs are open or something just happened."""
        recent = self.state.last_event_at and self._clock() - self.state.last_event_at < (
            ACTIVE_WINDOW
        )
        return bool(self.state.open_prs() or recent)

    async def _baseline(self) -> None:
        for item in await self.gh.get_all(f"/repos/{self.repo}/issues", params={"state": "open"}):
            self.state.issues[item["number"]] = _snapshot(item)
        for probe in PROBES:
            for item in await self._changed(probe):
                if probe == "issues":
                    self.state.issues[item["number"]] = _snapshot(item)
        await self._poll_branch()
        await self._poll_pulls()
        for number in self.state.open_prs():
            reviews = await self._reviews(number)
            self.state.reviews[number] = [r["id"] for r in reviews or []]
        await self._poll_checks()  # records what has finished; emits nothing yet
        await self._poll_deployments()
        self.state.baseline_at = self._clock()

    # ---- change detection ------------------------------------------------------

    async def _changed(self, probe: str) -> list[dict[str, Any]]:
        """Items updated since the probe's watermark ([] on a 304)."""
        path, params = PROBES[probe]
        page = await self.gh.get(
            path.format(repo=self.repo),
            params={**params, "per_page": 100},
            etag=self.state.etags.get(probe),
        )
        if page.not_modified:
            return []
        if page.etag:
            self.state.etags[probe] = page.etag
        mark = self.state.watermarks.get(probe)
        edge = set(self.state.edges.get(probe, []))
        items: list[dict[str, Any]] = []
        while True:
            for item in page.data:
                updated = _ts(item["updated_at"])
                if mark and updated and updated < mark:
                    page.next_url = None
                    break
                if mark and updated == mark and _edge_key(item) in edge:
                    continue  # processed in an earlier cycle
                items.append(item)
            if not page.next_url or mark is None:  # the baseline reads one page only
                break
            page = await self.gh.get(page.next_url)
        stamps = [t for t in (_ts(i["updated_at"]) for i in items) if t]
        if stamps:
            new_mark: datetime = max([*stamps, mark] if mark else stamps)
            at_mark = {_edge_key(i) for i in items if _ts(i["updated_at"]) == new_mark}
            if new_mark == mark:
                at_mark |= edge
            self.state.watermarks[probe] = new_mark
            self.state.edges[probe] = sorted(at_mark)
        return items

    # ---- issues and PRs --------------------------------------------------------

    async def _poll_issues(self) -> list[Event]:
        events: list[Event] = []
        for item in reversed(await self._changed("issues")):  # oldest change first
            number = item["number"]
            new = _snapshot(item)
            old = self.state.issues.get(number)
            if old and old.is_pr and old.state == "open" and new.state != "open":
                # A review and the merge it allowed can land in one cycle: read the
                # PR's reviews one last time, before it leaves the open set.
                events += await self._new_reviews(number)
            events += self._diff_issue(item, old, new)
            self.state.issues[number] = new
            if not (new.is_pr and new.state == "open"):
                self.state.reviews.pop(number, None)
                self.state.checks.pop(number, None)
                self.state.etags.pop(f"reviews:{number}", None)
                self.state.etags.pop(f"checks:{number}", None)
        return events

    def _diff_issue(
        self, item: dict[str, Any], old: IssueSnapshot | None, new: IssueSnapshot
    ) -> list[Event]:
        number = item["number"]
        stamp = item["updated_at"]
        assert self.state.baseline_at is not None

        def event(kind: EventKind, at: str | None, key: str = "", **payload: Any) -> Event:
            return Event(
                id=f"{self.repo}#{number}:{kind}:{key or stamp}",
                kind=kind,
                source="poll",
                repo=self.repo,
                number=number,
                actor=payload.pop("actor", None),
                occurred_at=_ts(at) or new.updated_at,
                payload={"is_pr": new.is_pr, "title": item.get("title"), **payload},
            )

        events: list[Event] = []
        if old is None:
            created = _ts(item["created_at"])
            if created and created < self.state.baseline_at:
                return [event(EventKind.ISSUE_UPDATED, stamp, state=new.state, labels=new.labels)]
            kind = EventKind.PR_OPENED if new.is_pr else EventKind.ISSUE_OPENED
            actor = _login(item.get("user"))
            events.append(event(kind, item["created_at"], "created", actor=actor))
            old = IssueSnapshot(is_pr=new.is_pr, state="open", updated_at=new.updated_at)
            old.content_hash = new.content_hash

        if old.state == "open" and new.state == "closed":
            if new.merged:
                merged_at = item["pull_request"]["merged_at"]
                events.append(event(EventKind.PR_MERGED, merged_at, merged_at))
            else:
                kind = EventKind.PR_CLOSED if new.is_pr else EventKind.ISSUE_CLOSED
                events.append(
                    event(kind, item.get("closed_at"), state_reason=item.get("state_reason"))
                )
        elif old.state == "closed" and new.state == "open":
            kind = EventKind.PR_REOPENED if new.is_pr else EventKind.ISSUE_REOPENED
            events.append(event(kind, stamp))
        for label in sorted(set(new.labels) - set(old.labels)):
            events.append(event(EventKind.LABEL_ADDED, stamp, f"{stamp}:+{label}", label=label))
        for label in sorted(set(old.labels) - set(new.labels)):
            events.append(event(EventKind.LABEL_REMOVED, stamp, f"{stamp}:-{label}", label=label))
        if new.content_hash != old.content_hash:
            events.append(event(EventKind.ISSUE_EDITED, stamp, f"{stamp}:edit"))
        return events

    # ---- comments --------------------------------------------------------------

    async def _poll_comments(self, probe: str) -> list[Event]:
        review = probe == "review_comments"
        events = []
        for item in reversed(await self._changed(probe)):
            created = item["created_at"] == item["updated_at"]
            if review:
                kind = (
                    EventKind.REVIEW_COMMENT_CREATED if created else EventKind.REVIEW_COMMENT_EDITED
                )
                number = int(item["pull_request_url"].rsplit("/", 1)[1])
                extra = {
                    "path": item.get("path"),
                    "line": item.get("line"),
                    "review_id": item.get("pull_request_review_id"),
                    "in_reply_to_id": item.get("in_reply_to_id"),
                }
            else:
                kind = EventKind.COMMENT_CREATED if created else EventKind.COMMENT_EDITED
                number = int(item["issue_url"].rsplit("/", 1)[1])
                extra = {}
            key = f"{item['id']}" if created else f"{item['id']}:{item['updated_at']}"
            events.append(
                Event(
                    id=f"{self.repo}:{kind}:{key}",
                    kind=kind,
                    source="poll",
                    repo=self.repo,
                    number=number,
                    actor=_login(item.get("user")),
                    occurred_at=_ts(item["updated_at"]) or self._clock(),
                    payload={
                        "comment_id": item["id"],
                        "body": item.get("body") or "",
                        "author_association": item.get("author_association"),
                        "url": item.get("html_url"),
                        **extra,
                    },
                )
            )
        return events

    # ---- main branch -----------------------------------------------------------

    async def _poll_pulls(self) -> list[Event]:
        """Open PRs' head commits: a new head (a push, or a new PR) is `pr_synchronized`.

        The issues probe can't see pushes: they only bump a PR's `updated_at`.
        """
        page = await self.gh.get(
            f"/repos/{self.repo}/pulls",
            params={"state": "open", "per_page": 100, **_SORTED},
            etag=self.state.etags.get("pulls"),
        )
        if page.not_modified:
            return []
        if page.etag:
            self.state.etags["pulls"] = page.etag
        first = self.state.baseline_at is None
        heads, events = {}, []
        for pr in page.data:
            number, head = pr["number"], pr["head"]
            heads[number] = head["sha"]
            if first or self.state.pr_heads.get(number) == head["sha"]:
                continue
            events.append(
                Event(
                    id=f"{self.repo}#{number}:pr_synchronized:{head['sha']}",
                    kind=EventKind.PR_SYNCHRONIZED,
                    source="poll",
                    repo=self.repo,
                    number=number,
                    actor=_login(pr.get("user")),
                    occurred_at=_ts(pr.get("updated_at")) or self._clock(),
                    payload={
                        "is_pr": True,
                        "head_sha": head["sha"],
                        "head_ref": head["ref"],
                        "base_ref": pr["base"]["ref"],
                        "before": self.state.pr_heads.get(number),
                    },
                )
            )
        self.state.pr_heads = heads
        return events

    async def _poll_branch(self) -> list[Event]:
        branch = self.state.branch
        page = await self.gh.get(
            f"/repos/{self.repo}/branches/{branch}", etag=self.state.etags.get("branch")
        )
        if page.not_modified:
            return []
        if page.etag:
            self.state.etags["branch"] = page.etag
        commit = page.data["commit"]
        before, after = self.state.branch_sha, commit["sha"]
        self.state.branch_sha = after
        if before is None or before == after:
            return []
        return [
            Event(
                id=f"{self.repo}:push:{branch}:{after}",
                kind=EventKind.PUSH,
                source="poll",
                repo=self.repo,
                actor=_login(commit.get("author")),
                occurred_at=_ts(commit["commit"]["committer"]["date"]) or self._clock(),
                payload={
                    "branch": branch,
                    "before": before,
                    "after": after,
                    "message": commit["commit"]["message"].split("\n", 1)[0],
                },
            )
        ]

    # ---- reviews ---------------------------------------------------------------

    async def _reviews(self, number: int) -> list[dict[str, Any]] | None:
        """Reviews of one PR, or None when unchanged since the last call."""
        key = f"reviews:{number}"
        page = await self.gh.get(
            f"/repos/{self.repo}/pulls/{number}/reviews",
            params={"per_page": 100},
            etag=self.state.etags.get(key),
        )
        if page.not_modified:
            return None
        if page.etag:
            self.state.etags[key] = page.etag
        reviews = list(page.data)
        while page.next_url:
            page = await self.gh.get(page.next_url)
            reviews.extend(page.data)
        return reviews

    async def _poll_reviews(self) -> list[Event]:
        events = []
        for number in self.state.open_prs():
            events += await self._new_reviews(number)
        return events

    async def _new_reviews(self, number: int) -> list[Event]:
        events: list[Event] = []
        reviews = await self._reviews(number)
        if reviews is not None:
            seen = set(self.state.reviews.get(number, []))
            for review in reviews:
                if review["id"] in seen or review.get("state") == "PENDING":
                    continue
                seen.add(review["id"])
                events.append(
                    Event(
                        id=f"{self.repo}:review:{review['id']}",
                        kind=EventKind.REVIEW_SUBMITTED,
                        source="poll",
                        repo=self.repo,
                        number=number,
                        actor=_login(review.get("user")),
                        occurred_at=_ts(review.get("submitted_at")) or self._clock(),
                        payload={
                            "review_id": review["id"],
                            "state": review["state"].lower(),
                            "commit_id": review.get("commit_id"),
                            "body": review.get("body") or "",
                            "author_association": review.get("author_association"),
                        },
                    )
                )
            self.state.reviews[number] = sorted(seen)
        return events

    # ---- CI checks -------------------------------------------------------------

    async def _poll_checks(self) -> list[Event]:
        """`checks_completed` once all CI check runs on an open PR's head finished.

        The factory's own checks don't count. A cancelled run (usually superseded)
        is neither a pass nor a failure. Each head commit's outcome is emitted once.
        """
        events: list[Event] = []
        for number in self.state.open_prs():
            sha = self.state.pr_heads.get(number)
            if not sha:
                continue
            key = f"checks:{number}"
            page = await self.gh.get(
                f"/repos/{self.repo}/commits/{sha}/check-runs",
                params={"per_page": 100, "filter": "latest"},
                etag=self.state.etags.get(key),  # another head's tag just doesn't match
            )
            if page.not_modified:
                continue
            if page.etag:
                self.state.etags[key] = page.etag
            runs = [r for r in page.data.get("check_runs", [])
                    if not r["name"].startswith(OWN_CHECKS)]  # fmt: skip
            if not runs or any(r["status"] != "completed" for r in runs):
                continue
            failed = [r for r in runs if r.get("conclusion") in FAILED]
            conclusion = "failure" if failed else "success"
            mark = f"{sha}:{conclusion}"
            first = self.state.baseline_at is None
            if self.state.checks.get(number) == mark:
                continue
            self.state.checks[number] = mark
            if first:
                continue
            events.append(
                Event(
                    id=f"{self.repo}#{number}:checks:{mark}",
                    kind=EventKind.CHECKS_COMPLETED,
                    source="poll",
                    repo=self.repo,
                    number=number,
                    occurred_at=max(
                        (t for t in (_ts(r.get("completed_at")) for r in runs) if t),
                        default=self._clock(),
                    ),
                    payload={
                        "is_pr": True,
                        "head_sha": sha,
                        "state": conclusion,
                        "failed": [
                            {"id": r["id"], "name": r["name"], "conclusion": r["conclusion"]}
                            for r in failed
                        ],
                    },
                )
            )
        return events

    # ---- deployments ---------------------------------------------------------------

    async def _poll_deployments(self) -> list[Event]:
        """`deployment_finished` when one of the newest deployments gets its first
        final status (success, failure or error). Running ones are re-checked every
        cycle; ETags make the unchanged ones free."""
        first = self.state.deployments is None
        known = self.state.deployments or {}
        page = await self.gh.get(
            f"/repos/{self.repo}/deployments",
            params={"per_page": DEPLOYS_WATCHED},
            etag=self.state.etags.get("deployments"),
        )
        listed: dict[int, dict[str, Any]] = {}
        if not page.not_modified:
            if page.etag:
                self.state.etags["deployments"] = page.etag
            listed = {d["id"]: d for d in page.data}
            known = {i: known.get(i, "") for i in listed}
            for gone in set(self.state.deployments or {}) - set(known):
                self.state.etags.pop(f"deploy:{gone}", None)
        events: list[Event] = []
        for dep_id, seen in known.items():
            if seen in DEPLOY_FINAL:
                continue
            key = f"deploy:{dep_id}"
            statuses = await self.gh.get(
                f"/repos/{self.repo}/deployments/{dep_id}/statuses",
                params={"per_page": 1},
                etag=self.state.etags.get(key),
            )
            if statuses.not_modified:
                continue
            if statuses.etag:
                self.state.etags[key] = statuses.etag
            if not statuses.data:
                continue
            latest = statuses.data[0]
            known[dep_id] = latest["state"]
            if first or latest["state"] not in DEPLOY_FINAL:
                continue
            dep = (
                listed.get(dep_id)
                or (await self.gh.get(f"/repos/{self.repo}/deployments/{dep_id}")).data
            )
            events.append(
                Event(
                    id=f"{self.repo}:deployment:{dep_id}:{latest['state']}",
                    kind=EventKind.DEPLOYMENT_FINISHED,
                    source="poll",
                    repo=self.repo,
                    actor=_login(dep.get("creator")),
                    occurred_at=_ts(latest.get("created_at")) or self._clock(),
                    payload={
                        "deployment": dep_id,
                        "environment": dep.get("environment"),
                        "sha": dep.get("sha"),
                        "state": latest["state"],
                        "url": latest.get("environment_url") or latest.get("log_url"),
                    },
                )
            )
        self.state.deployments = known
        return events


async def run_poller(
    poller: RepoPoller,
    event_log: EventLog,
    *,
    active_interval_s: float,
    idle_interval_s: float,
    on_polled: Callable[[list[Event]], Awaitable[None]] | None = None,
    on_events: Callable[[list[Event]], Awaitable[None]] | None = None,
    after_cycle: Callable[[], Awaitable[None]] | None = None,
    stop: asyncio.Event | None = None,
    once: bool = False,
    transient: tuple[type[Exception], ...] = (),
) -> None:
    """Poll forever (or once).

    GitHub errors, network errors and anything in `transient` (say, a database
    blip) fail the cycle and back off; they never end the loop.

    Every polled event goes to `on_polled` *before* the log, so a crash between
    the two can't lose an event: the next cycle polls it again. `on_polled` must
    therefore be idempotent (the job queue is, by key). Events new to the log then
    go to `on_events`.
    """
    stop = stop or asyncio.Event()
    failures = 0
    while not stop.is_set():
        interval = idle_interval_s
        # A cycle is all or nothing: if any step fails, the watermarks and ETags go
        # back to where they were so the next cycle sees the same changes again.
        before = poller.state.model_copy(deep=True)
        try:
            polled = await poller.poll_once()
            if polled and on_polled:
                await on_polled(polled)  # must be idempotent: may see repeats
            new = await event_log.append(polled)
            if new and on_events:
                await on_events(new)
            interval = active_interval_s if poller.is_active() else idle_interval_s
            failures = 0
        except (GitHubError, httpx.TransportError, *transient) as exc:
            # Network blips and GitHub errors fail the cycle, never the process.
            poller.state = before
            failures += 1
            interval = min(idle_interval_s * 2 ** (failures - 1), MAX_BACKOFF_S)
            log.warning(
                "poll cycle failed (%d in a row, next try in %.0fs): %s",
                failures, interval, f"{type(exc).__name__}: {exc}".rstrip(": "),
            )  # fmt: skip
            rate = poller.gh.rate_limit
            status = getattr(exc, "status", None)
            if status in (403, 429) and rate and rate.remaining == 0:
                interval = max(interval, (rate.reset_at - datetime.now(UTC)).total_seconds() + 1)
        if after_cycle:
            try:
                await after_cycle()
            except (httpx.TransportError, *transient) as exc:
                log.warning("after-cycle hook failed: %s: %s", type(exc).__name__, exc)
        if once:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)
