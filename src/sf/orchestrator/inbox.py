"""What is waiting on a person (ARCHITECTURE.md §3.1, the Inbox screen).

Computed from the current state on every read, so it never goes stale: an item leaves
the inbox when its feature or task moves on. A person sees the features they own;
admins also see features whose owner is missing or disabled, so nothing waits on nobody.
People also see the pull requests whose gate waits on them, and admins see foreign
commits on main and a broken protection of main (§6.6): SF stops merging over those.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from sf.accounts import User, UserStore
from sf.orchestrator.feature import Feature, FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.tasks import Task, TaskState, TaskStore
from sf.orchestrator.waiting import delivered

if TYPE_CHECKING:
    from sf.backup import BackupLog
    from sf.gate.watch import ForeignCommitStore, StatusStore
    from sf.orchestrator.pulls import PullStore
    from sf.orchestrator.steps import Steps

S, T = FeatureState, TaskState
STALE_BACKUP = timedelta(hours=48)

ItemKind = Literal["admin", "question", "blocked", "review", "task", "paused", "draft"]
_ORDER: dict[str, int] = {"admin": 0, "question": 1, "blocked": 2, "review": 3, "task": 4,
                          "paused": 5, "draft": 6}  # fmt: skip


class InboxItem(BaseModel):
    kind: ItemKind
    feature: int | None  # None: about the repo or a person's pull request
    title: str  # the feature's title
    what: str  # one line: what is waiting
    detail: str = ""  # Markdown: the factory's last question or warning, if any
    task_key: str | None = None
    since: datetime
    url: str

    pr: int | None = None
    repo: str = ""  # "": about the whole factory (backups)

    @property
    def key(self) -> str:
        """Stable while the item waits; a new key when it leaves and comes back. Feature
        numbers are unique across repos; pull request numbers and `main` aren't."""
        where = self.ref if self.feature is not None else f"{self.repo}{self.ref}"
        return f"{self.kind}:{where}:{self.since.isoformat()}"

    @property
    def ref(self) -> str:
        if self.feature is None:
            return f"#{self.pr}" if self.pr else "main"
        return f"F-{self.feature}" + (f"/{self.task_key}" if self.task_key else "")

    @property
    def summary(self) -> str:
        """What a notification or the digest says after the ref: the title of the feature
        or pull request, then what waits (a task's key, already in the ref, left out)."""
        what = self.what
        if self.task_key and what.startswith(self.task_key):
            what = what[len(self.task_key) :].lstrip(": ")
            what = what[:1].upper() + what[1:]
        return f"{self.title}: {what}"

    @property
    def headline(self) -> str:
        """One line naming the item: a notification's title. About the repo or the
        factory, the title says what it is about, so there is no ref."""
        if self.feature is None and self.pr is None:
            return self.summary
        return f"{self.ref} {self.summary}"


class Inbox:
    def __init__(
        self,
        features: FeatureStore,
        tasks: TaskStore,
        notes: NoteStore,
        users: UserStore,
        *,
        pulls: PullStore | None = None,
        foreign: ForeignCommitStore | None = None,
        statuses: StatusStore | None = None,
        backups: BackupLog | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.backups = backups
        self._clock = clock or (lambda: datetime.now().astimezone())
        self.features, self.tasks, self.notes, self.users = features, tasks, notes, users
        self.pulls, self.foreign, self.statuses = pulls, foreign, statuses

    async def for_user(self, user: User) -> list[InboxItem]:
        active = {u.username for u in await self.users.list() if not u.disabled}
        items: list[InboxItem] = []
        for feature in await self.features.recent():
            orphan = feature.owner is None or feature.owner not in active
            if feature.owner != user.username and not (user.is_admin and orphan):
                continue
            items += await self._feature_items(feature)
        items += await self._pull_items(user)
        if user.is_admin:
            items += await self._admin_items()
        return sorted(items, key=lambda i: (_ORDER[i.kind], i.since))

    async def _pull_items(self, user: User) -> list[InboxItem]:
        out = []
        for pull in await self.pulls.open() if self.pulls else []:
            gate = pull.data.get("gate") or {}
            if gate.get("sha") != pull.head_sha or gate.get("approved"):
                continue
            if user.username in gate.get("waiting_people", []):
                out.append(InboxItem(kind="review", feature=None, pr=pull.number,
                                     repo=pull.repo, title=pull.title,
                                     what="Pull request waits for your review",
                                     detail=gate.get("title", ""), since=pull.updated_at,
                                     url=pull_url(pull.repo, pull.number)))  # fmt: skip
        return out

    async def _admin_items(self) -> list[InboxItem]:
        out = []
        for f in await self.foreign.unacknowledged() if self.foreign else []:
            out.append(InboxItem(kind="admin", feature=None, repo=f.repo,
                                 title="Foreign commit on main",
                                 what=f"{f.sha[:7]} {f.message}".strip(),
                                 detail=f"By {f.author or 'someone'}, outside the merge path. "
                                 "SF doesn't merge until an admin acknowledges it.",
                                 since=f.seen_at, url="/admin"))  # fmt: skip
        for repo, status in (await self.statuses.all()).items() if self.statuses else []:
            if status.mode == "ruleset" and status.problems and status.checked_at:
                out.append(InboxItem(kind="admin", feature=None, repo=repo,
                                     title="Main isn't protected",
                                     what="SF stopped merging in this repo",
                                     detail="; ".join(status.problems),
                                     since=status.checked_at, url="/admin"))  # fmt: skip
        out += await self._backup_items()
        return out

    async def _backup_items(self) -> list[InboxItem]:
        """The last backup failed, or none has been verified for two days (§8.6)."""
        recent = await self.backups.recent(limit=1) if self.backups else []
        if not recent or self.backups is None:
            return []
        last, good = recent[0], await self.backups.last_good()
        if last.error:
            return [InboxItem(kind="admin", feature=None, title="The backup failed",
                              what="The last database backup failed", detail=last.error,
                              since=last.created_at, url="/admin")]  # fmt: skip
        if good is None or self._clock() - good.created_at > STALE_BACKUP:
            since = good.created_at if good else last.created_at
            return [InboxItem(kind="admin", feature=None, title="No recent backup",
                              what="No verified backup for two days",
                              detail="Is `sf serve` running? Run `sf backup` to make one now.",
                              since=since, url="/admin")]  # fmt: skip
        return []

    async def count(self, user: User) -> int:
        """The badge in the navigation: everything but drafts and paused features."""
        return sum(i.kind not in ("draft", "paused") for i in await self.for_user(user))

    async def _feature_items(self, f: Feature) -> list[InboxItem]:
        url = f"/features/{f.number}"

        def item(kind: ItemKind, what: str, **kw: object) -> InboxItem:
            fields = {"kind": kind, "feature": f.number, "repo": f.repo, "title": f.title,
                      "what": what, "since": f.updated_at, "url": url} | kw  # fmt: skip
            return InboxItem.model_validate(fields)

        out: list[InboxItem] = []
        if f.state == S.DRAFT and f.starts_when_ready_by:
            # It waits on SF, not on its owner, unless what it needs was cancelled (§5.9).
            found = await self.features.by_numbers(f.needs)
            waits = [n for n in f.needs if n in found and not delivered(found[n])]
            if gone := [n for n in waits if found[n].state == S.CANCELLED]:
                names = ", ".join(f"F-{n}" for n in gone)
                return [item("blocked", f"Waits for {names}, which was cancelled: start it "
                             "anyway or cancel it", since=found[gone[0]].updated_at)]  # fmt: skip
            names = ", ".join(f"F-{n}" for n in waits) or "its needs"
            return [item("draft", f"Starts by itself once {names} is delivered")]
        if f.state == S.DRAFT:
            return [item("draft", "Draft: not started yet")]
        if f.state in (S.DONE, S.CANCELLED):
            return []
        if f.paused_at:
            out.append(item("paused", f"Paused by {f.paused_by}", since=f.paused_at))
        if f.state in (S.NEEDS_INFO, S.BLOCKED_HUMAN):
            detail = await self._last_ask(f)
            if f.state == S.NEEDS_INFO:
                out.append(item("question", "The factory has questions", detail=detail))
            else:
                where = f.blocked_from.display if f.blocked_from else "planning"
                out.append(item("blocked", f"Stopped in {where}: needs you", detail=detail))
        for state, doc in ((S.SPEC_APPROVAL, "spec"), (S.PLAN_APPROVAL, "plan")):
            if f.state == state:
                gate = f.data.get("gate") or {}
                waiting = gate.get("title") if gate.get("kind") == doc else None
                out.append(item("review", f"The {doc} waits for review",
                                detail=waiting or "", url=f"{url}/{doc}"))  # fmt: skip
        tasks = await self.tasks.for_feature(f.repo, f.number)
        steps = await self._steps(f, tasks)
        for task in tasks:
            stalled = task.state == T.IN_REVIEW and task.data.get("stalled")
            detail = ""
            if task.state == T.BLOCKED_HUMAN:
                what = f"{task.key} stopped: {task.data.get('blocked') or 'needs you'}"
            elif task.state == T.SPEC_CHANGE_REQUESTED:
                what = f"{task.key}: the coder found a problem with the spec"
            elif stalled:
                what, detail = stalled_why(task)
            elif task.state == T.IN_REVIEW and needs_people(task.data.get("gate")):
                reasons = review_reasons(task.data.get("gate"))
                out.append(item("review", f"{task.key} waits for your review"
                                + (f": {short(reasons[0])}" if reasons else "")
                                + (f" (and {len(reasons) - 1} more)" if len(reasons) > 1 else ""),
                                detail="\n".join(f"- {r}" for r in reasons)
                                or task.data["gate"].get("title", ""), task_key=task.key,
                                since=task.updated_at, url=f"{url}/tasks/{task.key}"))  # fmt: skip
                continue
            elif (step := steps.task(task) if steps else None) and step.kind == "stuck":
                what = f"{task.key}: no progress for a while"
                detail = (
                    "Nothing has run for it for over half an hour and nothing is queued. "
                    "Open the task to see its last step; **Retry** starts it again."
                )
            else:
                continue
            out.append(item("task", what.splitlines()[0], task_key=task.key, detail=detail,
                            since=task.updated_at, url=f"{url}/tasks/{task.key}"))  # fmt: skip
        return out

    async def _steps(self, f: Feature, tasks: list[Task]) -> Steps | None:
        """Steps for the feature's tasks, only when one could be stuck (7.1): in flight,
        unchanged for longer than the stuck limit."""
        from sf.orchestrator.steps import STUCK_AFTER, Steps, snapshot

        now = self._clock()
        if not any(t.state in (T.IN_PROGRESS, T.IN_REVIEW) and now - t.updated_at > STUCK_AFTER
                   for t in tasks):  # fmt: skip
            return None
        return Steps(await snapshot(self.features.pool), [f], tasks)

    async def _last_ask(self, f: Feature) -> str:
        """The factory's latest question or warning (posted just before it stopped)."""
        for note in reversed(await self.notes.for_feature(f.repo, f.number)):
            if note.kind in ("question", "warning") and note.task_key is None:
                return note.body
        return ""


def pull_url(repo: str, number: int) -> str:
    """A person's pull request in the UI: numbers repeat across repos, so the repo is in it."""
    return f"/pulls/{repo}/{number}"


def review_reasons(gate: dict[str, Any] | None) -> list[str]:
    """Why a task's gate needs a person, from its summary ("A human must review: …")."""
    out = []
    for line in str((gate or {}).get("summary") or "").splitlines():
        line = line.strip().removeprefix("- ")
        if line.startswith("A human must review: "):
            out.append(line.removeprefix("A human must review: ").rstrip("."))
    return out


def short(text: str, limit: int = 90) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def stalled_why(task: Task) -> tuple[str, str]:
    """A task at the fix limit (7.7): what waits, naming what wasn't settled, and the
    details with what a person can do."""
    stuck: list[str] = task.data.get("stuck_on") or []
    first = stuck[0].split(": ", 1)[0].strip("`") if stuck else ""
    what = (f"{task.key} reached the fix limit: the reviewer and the coder disagree on "
            f"`{first}`" + (f" and {len(stuck) - 1} more" if len(stuck) > 1 else "")
            if stuck else f"{task.key} reached the fix limit: review it")  # fmt: skip
    detail = "\n".join(f"- {s}" for s in stuck)
    detail += ("\n\n" if detail else "") + (
        "Approve it as it is on the task screen (your approval stands in for the code "
        "reviewer's), fix the branch yourself, or press **Retry** for more rounds."
    )
    return what, detail


def needs_people(gate: dict[str, object] | None) -> bool:
    """Whether a task's gate waits on a person (not only on the reviewer agent or CI)."""
    if not gate or gate.get("approved"):
        return False
    waiting = gate.get("waiting") or []
    return any(w != "code_reviewer" for w in waiting)  # type: ignore[union-attr]
