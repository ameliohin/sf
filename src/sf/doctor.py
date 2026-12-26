"""`sf doctor`: is this factory set up to run safely (ARCHITECTURE.md §6.6, §8.1)?

Each check says what it found and, when something is wrong, what to do. A failed check
makes `sf doctor` exit non-zero; a warning doesn't.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

from sf.accounts import TeamStore, UserStore
from sf.db import Pool, bundled_migrations
from sf.gate.store import AccountDirectory
from sf.gate.watch import ForeignCommitStore, MainWatch
from sf.github.errors import GitHubError
from sf.github.repo import Repo
from sf.policy import POLICY_PATH, load_policy
from sf.repo.cd import workflows_allowed
from sf.repo.graph import CONFIG_PATH

Status = Literal["ok", "warn", "fail"]
MARK = {"ok": "✓", "warn": "⚠", "fail": "✗"}

# What SF uses (§8.1): permission → the access it needs at least.
NEEDED = {"contents": "write", "pull_requests": "write", "checks": "write",
          "actions": "read", "deployments": "read", "metadata": "read"}  # fmt: skip
NOT_NEEDED = ("issues",)
# `workflows: write` is needed only where a repo lets SF write CD (§10): checked per repo.


class Check(BaseModel):
    status: Status
    text: str
    fix: str = ""

    def line(self) -> str:
        return f"{MARK[self.status]} {self.text}" + (f"\n  → {self.fix}" if self.fix else "")


def permission_checks(granted: dict[str, str]) -> list[Check]:
    rank = {"read": 1, "write": 2, "admin": 3}
    out = []
    missing = [f"{p}: {need}" for p, need in NEEDED.items()
               if rank.get(granted.get(p, ""), 0) < rank[need]]  # fmt: skip
    if missing:
        out.append(Check(status="fail", text=f"the App lacks {', '.join(missing)}",
                         fix="raise them in the App's settings, then accept the new "
                         "permissions on the installation"))  # fmt: skip
    else:
        out.append(Check(status="ok", text="the App has the permissions SF uses"))
    extra = [p for p in NOT_NEEDED if p in granted]
    if extra:
        out.append(Check(status="warn", text=f"the App still has {', '.join(extra)} access",
                         fix="SF no longer uses it (GitHub is only for code)"))  # fmt: skip
    return out


async def database_checks(pool: Pool) -> list[Check]:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT version FROM schema_migrations")
        applied = {r["version"] for r in await cur.fetchall()}
    pending = [name for version, name, _ in bundled_migrations() if version not in applied]
    if pending:
        return [Check(status="fail", text=f"{len(pending)} migration(s) not applied: "
                      + ", ".join(pending), fix="run `sf db migrate`")]  # fmt: skip
    return [Check(status="ok", text="the database is up to date")]


async def repo_checks(
    pool: Pool,
    repo: Repo,
    watch: MainWatch,
    *,
    migrated: bool = True,
    granted: dict[str, str] | None = None,
) -> list[Check]:
    """What GitHub and the policy say about `repo`. Before `sf db migrate`, the checks
    that read the factory's own tables are skipped: the migration check already fails.
    `granted`: the App's permissions, to check what the repo's config asks for."""
    out: list[Check] = []
    try:
        main = await repo.branch_sha("main")
    except GitHubError as exc:
        return [Check(status="fail", text=f"can't read {repo.repo}: {exc}",
                      fix="install the App on the repo")]  # fmt: skip
    if main is None:
        return [Check(status="fail", text=f"{repo.repo} has no main branch")]
    out.append(Check(status="ok", text=f"{repo.repo}: main is at {main[:7]}"))

    status = await watch.protection(repo.repo)
    if status.mode == "unprotected":
        out.append(Check(status="warn", text="main is unprotected (main_protection: "
                         "unprotected): SF detects foreign commits instead of GitHub "
                         "preventing them", fix="fine for one person or a playground; with "
                         "other writers, enforce the ruleset (§6.6)"))  # fmt: skip
    elif status.problems:
        out.append(Check(status="fail", text="main isn't protected as required: "
                         + "; ".join(status.problems),
                         fix="add a ruleset on main: require PRs with 0 approvals, the "
                         "checks sf/gate and your CI, block force pushes and deletion, no "
                         "bypass for the App. On GitHub Free with a private repo, set "
                         "`main_protection: unprotected` in .factory/config.yaml"))  # fmt: skip
    else:
        out.append(Check(status="ok", text="main is protected by a ruleset"))

    foreign = await ForeignCommitStore(pool).unacknowledged(repo.repo) if migrated else []
    if foreign:
        shas = ", ".join(f.sha[:7] for f in foreign[:5])
        out.append(Check(status="fail", text=f"{len(foreign)} foreign commit(s) on main "
                         f"({shas}): SF doesn't merge until an admin acknowledges them",
                         fix="review them on the Admin page of the UI"))  # fmt: skip

    config = await repo.file(CONFIG_PATH, "main")
    if workflows_allowed(config[0] if config else None):
        if granted is not None and granted.get("workflows") != "write":
            out.append(Check(status="fail", text="the repo lets SF write workflows "
                             "(cd.write_workflows), but the App lacks workflows: write",
                             fix="add the Workflows permission (read and write) in the App's "
                             "settings and accept it on the installation, or turn "
                             "cd.write_workflows off"))  # fmt: skip
        else:
            out.append(Check(status="ok", text="SF may write workflows here (cd."
                             "write_workflows); a person approves each change"))  # fmt: skip

    found = await repo.file(POLICY_PATH, "main")
    try:
        policy = load_policy(found[0] if found else None)
    except ValueError as exc:
        return [*out, Check(status="fail", text=f"{POLICY_PATH} on main is invalid: {exc}")]
    if found is None:
        out.append(Check(status="warn", text=f"no {POLICY_PATH} on main: the bundled "
                         "default policy applies",
                         fix="commit one, from src/sf/templates/factory/policy.yaml"))  # fmt: skip
    if migrated:  # the accounts' columns come from the migrations
        directory = AccountDirectory(UserStore(pool), TeamStore(pool))
        admins: set[str] = set()
        for member in policy.roles.factory_admins:
            admins |= await directory.members(member)
        if not admins:
            out.append(Check(status="fail", text="no active factory user is a factory_admin "
                             f"({', '.join(policy.roles.factory_admins)})",
                             fix="create the account (`sf user create`), or fix "
                             f"roles.factory_admins in {POLICY_PATH}"))  # fmt: skip
        else:
            out.append(Check(status="ok", text=f"factory admins: {', '.join(sorted(admins))}"))
    if not policy.owners:
        out.append(Check(status="warn", text="the policy names no owners: CODEOWNERS "
                         "decides the tech owners", fix=f"add an `owners:` section to "
                         f"{POLICY_PATH}"))  # fmt: skip
    return out


def summary(checks: list[Check]) -> tuple[str, int]:
    failed = sum(c.status == "fail" for c in checks)
    warned = sum(c.status == "warn" for c in checks)
    text = "\n".join(c.line() for c in checks)
    verdict = (f"{failed} problem(s) to fix" if failed else "ready") + (
        f", {warned} warning(s)" if warned else "")  # fmt: skip
    return f"{text}\n\n{verdict}", 1 if failed else 0


def app_permissions(app: dict[str, Any]) -> dict[str, str]:
    return dict(app.get("permissions") or {})
