"""Deployment tracking (ARCHITECTURE.md §4.3 merged, §10).

SF never deploys: the repo's own CD does, and reports to the GitHub Deployments
API (GitHub Actions does when a job names an `environment`). SF only watches.

A merged task's deploy targets are the environments of the packages its change
affects (`[tool.sf] deploy_targets` in their manifests), read at the merge commit.
The task reaches an environment when a deployment there succeeded on a commit
that contains its merge commit: a later deploy carries the earlier merges too.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from sf.github.repo import Repo
from sf.repo import load_repo_graph
from sf.repo.graph import GraphError
from sf.workspace import RepoMirror

log = logging.getLogger(__name__)

FAILED = frozenset({"failure", "error"})

EnvState = Literal["waiting", "in_progress", "success", "failure"]


class EnvDeploy(BaseModel):
    """Where one deploy target stands for a merged task."""

    state: EnvState = "waiting"
    deployment: int | None = None  # the deployment the state comes from
    sha: str | None = None
    url: str | None = None  # the environment's URL, else the deployment's log
    env_url: str | None = None  # the environment's URL alone: where smoke checks go

    def link(self, env: str) -> str:
        return f"[{env}]({self.url})" if self.url else f"`{env}`"


def ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def env_status(repo: Repo, env: str, merge_sha: str, merged_at: datetime) -> EnvDeploy:
    """The task's state in `env`: the newest deployment containing its merge commit
    that succeeded, else the newest one containing it (running or failed)."""
    newest: EnvDeploy | None = None
    for dep in await repo.deployments(env):  # newest first
        if ts(dep["created_at"]) < merged_at:
            break  # made before the merge: can't contain it, nor can older ones
        if not await repo.contains(merge_sha, dep["sha"]):
            continue
        statuses = await repo.deployment_statuses(dep["id"])  # newest first
        url = next((s.get("environment_url") or s.get("log_url") for s in statuses
                    if s.get("environment_url") or s.get("log_url")), None)  # fmt: skip
        env_url = next((s["environment_url"] for s in statuses if s.get("environment_url")),
                       None)  # fmt: skip
        found = EnvDeploy(deployment=dep["id"], sha=dep["sha"], url=url, env_url=env_url)
        if any(s["state"] == "success" for s in statuses):
            return found.model_copy(update={"state": "success"})
        latest = statuses[0]["state"] if statuses else "pending"
        if latest == "inactive":
            continue  # retired without succeeding
        if newest is None:
            newest = found.model_copy(
                update={"state": "failure" if latest in FAILED else "in_progress"}
            )
    return newest or EnvDeploy()


class DeployTracker:
    def __init__(self, mirrors: dict[str, RepoMirror]) -> None:
        self.mirrors = mirrors

    async def targets(self, repo: str, sha: str, changed: list[str]) -> list[str]:
        """The environments a change merged as `sha` must reach ([] when no CD applies)."""
        async with self.mirrors[repo].checkout(sha) as ws:
            try:
                return load_repo_graph(ws.path).deploy_targets(changed)
            except GraphError as exc:
                log.warning("%s@%s: no deploy targets: %s", repo, sha[:12], exc)
                return []

    async def status(self, repo: Repo, env: str, merge_sha: str, merged_at: datetime) -> EnvDeploy:
        return await env_status(repo, env, merge_sha, merged_at)
