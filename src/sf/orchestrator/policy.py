"""Policy changes from the factory UI (roadmap 5.7, ARCHITECTURE.md §6.3).

The policy editor never changes `.factory/` itself: `policy.propose` commits the edited
files to a branch and opens a pull request, which the pulls flow then gates like any PR a
person opened, with one more requirement: `factory_admins`, as the policy on `main` names
them (`Gatekeeper._factory_admins`). The PR counts as its proposer's, so they don't approve
it alone unless solo mode lets them.

One open policy PR per repo: a later proposal updates it instead of opening another, and
the editor starts from what it holds. A proposal made from files that have changed since
(on main, or on the PR's branch) is refused, so nobody's change is overwritten unseen.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sf.gate.store import content_hash
from sf.github.repo import FileChange, Repo
from sf.jobs.queue import Job, JobQueue
from sf.orchestrator.inbox import pull_url
from sf.orchestrator.pulls import Pull, PullStore
from sf.policy.editor import changes

log = logging.getLogger(__name__)

BRANCH = "sf/policy-"


async def open_policy_pull(pulls: PullStore, repo: str) -> Pull | None:
    """The repo's open policy PR, if any."""
    found = [p for p in await pulls.open() if p.repo == repo and p.head_ref.startswith(BRANCH)]
    return found[-1] if found else None


def base_hash(text: str | None) -> str:
    """What a proposal says it started from: a file's hash, or "" for a missing file."""
    return content_hash(text) if text is not None else ""


class PolicyFlow:
    def __init__(
        self,
        repos: Callable[[str], Repo],
        pulls: PullStore,
        queue: JobQueue,
        *,
        ui_url: str | None = None,
    ) -> None:
        self.repos = repos
        self.pulls = pulls
        self.queue = queue
        self.ui_url = ui_url

    async def propose(self, job: Job) -> dict[str, Any]:
        """`policy.propose`: commit the edited files and open (or update) the policy PR.
        Payload: repo, by, note, files {path: text}, base {path: hash it started from}."""
        p = job.payload
        repo = self.repos(p["repo"])
        current = await open_policy_pull(self.pulls, p["repo"])
        if current is not None:
            branch, parent = current.head_ref, await repo.branch_sha(current.head_ref)
        else:
            branch, parent = f"{BRANCH}{job.id}", await repo.branch_sha("main")
        if parent is None:
            raise LookupError(f"{p['repo']}: no branch {'main' if current is None else branch}")
        olds: dict[str, str | None] = {}
        for path in p["files"]:
            found = await repo.file(path, parent)
            olds[path] = found[0] if found else None
            if base_hash(olds[path]) != p["base"].get(path, ""):
                where = f"the pull request #{current.number}" if current else "main"
                return {"refused": f"{path} changed on {where} since the editor read it: "
                        "open the editor again and redo the change"}  # fmt: skip
        changed = {path: text for path, text in p["files"].items() if text != olds[path]}
        if not changed:
            return {"unchanged": True, **({"pr": current.number} if current else {})}

        summary = [f"- {path}: {line}" for path in changed
                   for line in changes(olds[path] or "", changed[path])]  # fmt: skip
        note = (p.get("note") or "").strip()
        message = (f"Policy change proposed in the factory by {p['by']}\n\n"
                   + (f"{note}\n\n" if note else "") + "\n".join(summary))  # fmt: skip
        sha = await repo.commit_files(
            branch, parent=parent, message=message,
            files={path: FileChange(text.encode()) for path, text in changed.items()},
        )  # fmt: skip
        page = f"{self.ui_url.rstrip('/')}" if self.ui_url else None
        pr = await repo.open_pull(
            head=branch, base="main",
            title=f"Policy change from the factory ({p['by']})",
            body=(f"Proposed in the factory by **{p['by']}**.\n\n" + (f"{note}\n\n" if note else "")
                  + "What changes:\n" + "\n".join(summary)
                  + "\n\n`factory_admins` approve it in the factory; SF merges it then."),
        )  # fmt: skip
        pull = await self.pulls.upsert(p["repo"], pr)
        await self.pulls.update(pull, opened_by=p["by"], policy=True)
        await self.queue.enqueue(
            "pr.review", {"repo": p["repo"], "number": pull.number},
            key=f"pr.review:{p['repo']}#{pull.number}:{sha}",
        )  # fmt: skip
        log.info("policy change by %s: %s#%s (%s)", p["by"], p["repo"], pull.number,
                 ", ".join(changed))  # fmt: skip
        url = f"{page}{pull_url(p['repo'], pull.number)}" if page else None
        return {"pr": pull.number, "branch": branch, "files": sorted(changed),
                **({"url": url} if url else {})}  # fmt: skip
