"""Job handlers. Each takes a claimed job and returns a small result dict."""

from __future__ import annotations

from typing import Any

from sf.github.client import GitHubClient
from sf.jobs.queue import Job
from sf.jobs.worker import Handler


def make_handlers(gh: GitHubClient) -> dict[str, Handler]:
    async def ping(job: Job) -> dict[str, Any]:
        p = job.payload
        marker = f"<!-- sf:artifact ping job={job.id} -->"
        url = f"/repos/{p['repo']}/issues/{p['number']}/comments"
        # Idempotent: a retried job finds its earlier reply instead of posting twice.
        for comment in await gh.get_all(url):
            if marker in (comment.get("body") or ""):
                return {"comment_id": comment["id"], "reused": True}
        body = (
            f"pong 🏓 @{p['actor']}\n\n"
            f"Event `{p['event_id']}` → job {job.id} (attempt {job.attempts}).\n\n{marker}"
        )
        comment = await gh.post(url, {"body": body})
        return {"comment_id": comment["id"]}

    return {"ping": ping}
