"""The policy editor (roadmap 5.7): `.factory/` edited from a form or as YAML, kept as people
wrote it, checked, and proposed as a pull request that `factory_admins` approve."""

from __future__ import annotations

from typing import Any, cast

import httpx
import pytest

from sf.accounts import UserStore
from sf.db import Pool
from sf.gate.store import ApprovalStore, content_hash
from sf.github.repo import FileChange, Repo
from sf.jobs.queue import JobQueue
from sf.orchestrator.policy import PolicyFlow, base_hash
from sf.orchestrator.pulls import PullStore
from sf.policy import POLICY_PATH
from sf.policy.editor import (
    CONFIG_PATH,
    EditError,
    apply,
    changes,
    check,
    diff,
    diff_rows,
    edit,
    form_values,
    starting_texts,
)
from sf.templates import read_template
from sf.web import create_app
from tests.test_feature_actions import as_user
from tests.test_main_and_pulls import MainRepo, job, people, pull_flow

TEMPLATE, CONFIG = read_template("factory/policy.yaml"), read_template("factory/config.yaml")
REPO = "o/r"


def changed_lines(old: str, new: str) -> list[str]:
    sign = {"add": "+", "del": "-"}
    return [f"{sign[k]}{line}" for k, line in diff_rows(diff(old, new, "p")) if k in sign]


# ---- the text side ---------------------------------------------------------------------


def test_the_form_reads_the_files_with_the_policy_defaults() -> None:
    values = form_values(TEMPLATE, CONFIG)
    assert values["roles.factory_admins"] == "you" and values["owners"] == "*: you"
    assert values["solo_mode"] == "1" and values["forbid_self_approval"] == ""
    assert values["limits.budget_usd_per_day"] == ""  # commented out: no cap
    assert values["limits.max_critic_rounds"] == "2"  # missing: the default
    assert values["reminders.remind_after"] == "24h" and values["main_protection"] == "ruleset"
    texts = starting_texts(None, "main_protection: unprotected\n")
    assert texts[0] == TEMPLATE and "has no `.factory/policy.yaml`" in texts[2][0]
    assert edit(TEMPLATE, CONFIG, values) == (TEMPLATE, CONFIG)  # nothing touched, no change


def test_an_edit_keeps_every_comment_and_column() -> None:
    form = form_values(TEMPLATE, CONFIG) | {
        "roles.factory_admins": "alexander, team:ops",
        "limits.max_review_rounds": "5",
        "limits.budget_usd_per_day": "20",
        "limits.max_critic_rounds": "3",
        "solo_mode": "",
        "owners": "*: alexander\nservices/**: team:ops",
        "main_protection": "unprotected",
    }
    policy, config = edit(TEMPLATE, CONFIG, form)
    assert changed_lines(TEMPLATE, policy) == [
        '-  factory_admins:    ["you"]      # replace with your factory username, or "team:<name>"',
        '+  factory_admins:    ["alexander", "team:ops"] # replace with your factory username, '
        'or "team:<name>"',
        '-  "*":               ["you"]',
        '+  "*": ["alexander"]',
        '+  "services/**": ["team:ops"]',
        "-solo_mode: true                   # one approval counts for every role the approver "
        "holds",
        "+solo_mode: false                  # one approval counts for every role the approver "
        "holds",
        "-  max_review_rounds: 3",
        "+  max_review_rounds: 5",
        # commented-out examples are taken, their comment column kept
        "-  # budget_usd_per_day: 20       # this repo's agent runs per day; new work waits for "
        "tomorrow",
        "+  budget_usd_per_day: 20         # this repo's agent runs per day; new work waits for "
        "tomorrow",
        "-  # max_critic_rounds: 2          # revisions a spec or plan critic asks for before "
        "people review",
        "+  max_critic_rounds: 3            # revisions a spec or plan critic asks for before "
        "people review",
    ]
    assert changed_lines(CONFIG, config) == ["-main_protection: ruleset",
                                             "+main_protection: unprotected"]  # fmt: skip
    assert '# "services/export/**": ["team:export"]' in policy  # a comment inside owners
    again = edit(policy, config, form_values(policy, config) | {"limits.budget_usd_per_day": ""})
    assert "budget_usd_per_day" not in again[0] and "max_critic_rounds: 3" in again[0]


def test_layouts_the_editor_follows_and_ones_it_refuses() -> None:
    block = "roles:\n  factory_admins:\n    - alexander\n    - dana   # two\n  x: 1\n"
    assert apply(block, {("roles", "factory_admins"): ["dana"]}) == (
        'roles:\n  factory_admins: ["dana"]\n  x: 1\n'
    )
    assert apply("a: 1\n", {("limits", "max_review_rounds"): 4}) == (
        "a: 1\n\nlimits:\n  max_review_rounds: 4\n"
    )
    assert apply("limits:\n  max_task_attempts: 3\n", {("limits", "max_review_rounds"): 4}) == (
        "limits:\n  max_task_attempts: 3\n  max_review_rounds: 4\n"
    )
    with pytest.raises(EditError, match="edit it as YAML"):
        apply("limits: {max_review_rounds: 3}\n", {("limits", "max_review_rounds"): 4})
    with pytest.raises(ValueError, match="Review rounds: a whole number"):
        edit(TEMPLATE, CONFIG, form_values(TEMPLATE, CONFIG) | {"limits.max_review_rounds": "x"})
    with pytest.raises(ValueError, match="owners, line 1"):
        edit(TEMPLATE, CONFIG, form_values(TEMPLATE, CONFIG) | {"owners": "no colon"})


def test_checks_name_what_stops_a_proposal() -> None:
    assert check(TEMPLATE, CONFIG, users=["you"], teams=[]) == []
    problems = check(TEMPLATE.replace('["you"]      # replace', '["you", "team:ops", "bob"] #'),
                     CONFIG, users=["you"], teams=[])  # fmt: skip
    assert problems == ["roles.factory_admins: no team 'ops' in the factory",
                        "roles.factory_admins: no active user 'bob' in the factory"]  # fmt: skip
    assert check("roles: [\n", CONFIG, users=[], teams=[])[0].startswith("policy.yaml isn't valid")
    broken = check(TEMPLATE.replace("max_review_rounds: 3", "max_review_rounds: 0"),
                   "main_protection: maybe\n", users=["you"], teams=[])  # fmt: skip
    assert any(p.startswith("policy.yaml: limits.max_review_rounds") for p in broken)
    assert any(p.startswith("config.yaml: main_protection") for p in broken)


def test_changes_in_words() -> None:
    assert changes("a: 1\nb: {c: [x]}\n", "a: 2\nb: {c: [x, y]}\nd: true\n") == [
        "`a`: 1 → 2", '`b.c`: ["x"] → ["x", "y"]', "`d` added: true",
    ]  # fmt: skip
    assert changes("a: 1\nb: 2\n", "a: 1\n") == ["`b` removed (was 2)"]


# ---- the pull request ------------------------------------------------------------------


class PolicyRepo:
    """GitHub for the proposal: main and branches as files, commits and one PR."""

    def __init__(self, main: dict[str, str]) -> None:
        self.refs: dict[str, dict[str, str]] = {"main": dict(main)}
        self.commits: list[tuple[str, str, dict[str, str], str]] = []
        self.pulls: dict[str, dict[str, Any]] = {}

    async def branch_sha(self, branch: str) -> str | None:
        return branch if branch in self.refs else None

    async def file(self, path: str, ref: str) -> tuple[str, str] | None:
        files = self.refs.get(ref, {})
        return (files[path], "blob") if path in files else None

    async def commit_files(self, branch: str, *, parent: str, files: dict[str, FileChange],
                           message: str) -> str:  # fmt: skip
        texts = {p: c.content.decode() for p, c in files.items()}
        self.refs[branch] = self.refs[parent] | texts
        self.commits.append((branch, parent, texts, message))
        return f"sha{len(self.commits)}"

    async def open_pull(self, *, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        if head not in self.pulls:
            self.pulls[head] = {"number": 30 + len(self.pulls), "title": title, "body": body,
                                "user": {"login": "sf-bot[bot]"}, "html_url": "u",
                                "head": {"sha": "h", "ref": head}}  # fmt: skip
        return self.pulls[head]


def propose_job(files: dict[str, str], base: dict[str, str], *, by: str = "alexander") -> Any:
    j = job("policy.propose", repo=REPO, by=by, files=files, base=base, note="Fewer rounds")
    return j.model_copy(update={"id": 7})


async def test_a_proposal_opens_then_updates_one_pull_request(pool: Pool) -> None:
    fake = PolicyRepo({POLICY_PATH: TEMPLATE})
    queue = JobQueue(pool)
    flow = PolicyFlow(lambda r: cast(Repo, fake), PullStore(pool), queue, ui_url="https://sf.t")
    new = TEMPLATE.replace("max_review_rounds: 3", "max_review_rounds: 2")
    result = await flow.propose(propose_job({POLICY_PATH: new}, {POLICY_PATH: base_hash(TEMPLATE)}))
    assert result == {"pr": 30, "branch": "sf/policy-7", "files": [POLICY_PATH],
                      "url": "https://sf.t/pulls/o/r/30"}  # fmt: skip
    ((branch, parent, files, message),) = fake.commits
    assert (branch, parent, files) == ("sf/policy-7", "main", {POLICY_PATH: new})
    assert message.startswith("Policy change proposed in the factory by alexander\n\nFewer rounds")
    assert "`limits.max_review_rounds`: 3 → 2" in message
    assert "`limits.max_review_rounds`: 3 → 2" in fake.pulls["sf/policy-7"]["body"]
    pull = await PullStore(pool).get(REPO, 30)
    assert pull and pull.data["opened_by"] == "alexander" and pull.data["policy"]
    assert [(j.kind, j.payload) for j in await queue.list()] == [
        ("pr.review", {"repo": REPO, "number": 30})]  # fmt: skip

    # A second proposal builds on the open PR's branch, so it updates that PR.
    newer = new.replace("max_task_attempts: 3", "max_task_attempts: 4")
    config = "main_protection: unprotected\n"
    second = propose_job({POLICY_PATH: newer, CONFIG_PATH: config},
                         {POLICY_PATH: base_hash(new), CONFIG_PATH: ""})  # fmt: skip
    assert (await flow.propose(second))["branch"] == "sf/policy-7"
    assert fake.commits[-1][:2] == ("sf/policy-7", "sf/policy-7") and len(fake.pulls) == 1
    assert fake.refs["sf/policy-7"] == {POLICY_PATH: newer, CONFIG_PATH: config}

    # Started from files that changed since: refused, nothing committed.
    stale = propose_job({POLICY_PATH: TEMPLATE}, {POLICY_PATH: base_hash(new)})
    refused = await flow.propose(stale)
    assert "changed on the pull request #30 since the editor read it" in refused["refused"]
    assert len(fake.commits) == 2
    same = propose_job({POLICY_PATH: newer}, {POLICY_PATH: base_hash(newer)})
    assert await flow.propose(same) == {"unchanged": True, "pr": 30}


# ---- the gate --------------------------------------------------------------------------


async def test_factory_admins_approve_a_policy_change_and_its_proposer_alone_cannot(
    pool: Pool,
) -> None:
    await people(pool)  # alexander (admin, the test policy's factory_admins) and dana
    fake = MainRepo()
    fake.branch_name, fake.opened, fake.number, fake.head = "sf/policy-7", 1, 30, "p1"
    fake.files = [{"filename": ".factory/policy.yaml", "additions": 1, "deletions": 1}]
    flow, pulls = pull_flow(pool, fake), PullStore(pool)
    await pulls.upsert(REPO, fake.pr())
    pull = await pulls.get(REPO, 30)
    assert pull is not None
    await pulls.update(pull, opened_by="dana")

    await flow.review(job("pr.review", repo=REPO, number=30))
    pull = await pulls.get(REPO, 30)
    assert pull and pull.data["gate"]["waiting"] == ["factory_admins"]
    assert pull.data["gate"]["waiting_people"] == ["alexander"]
    await ApprovalStore(pool).record(pull.item, subject="p1", username="dana", verdict="approve")
    assert "merged" not in await flow.review(job("pr.review", repo=REPO, number=30))
    await ApprovalStore(pool).record(pull.item, subject="p1", username="alexander",
                                     verdict="approve")  # fmt: skip
    assert (await flow.review(job("pr.review", repo=REPO, number=30)))["merged"]


async def test_the_factory_s_admins_decide_when_the_policy_s_admins_match_nobody(
    pool: Pool,
) -> None:
    await people(pool)
    fake = MainRepo()
    fake.main[POLICY_PATH] = fake.main[POLICY_PATH].replace(
        'factory_admins: ["alexander"]', 'factory_admins: ["you"]'
    )  # the template's placeholder
    fake.branch_name, fake.opened, fake.number, fake.head = "sf/policy-8", 1, 31, "p2"
    fake.files = [{"filename": ".factory/policy.yaml"}, {"filename": "apps/web/x.ts"}]
    flow, pulls = pull_flow(pool, fake), PullStore(pool)
    await flow.review(job("pr.review", repo=REPO, number=31))
    pull = await pulls.get(REPO, 31)
    assert pull is not None
    # Code changed too: its owners (team web) and the admins, here alexander.
    assert pull.data["gate"]["waiting"] == ["tech_owners (apps/web)", "factory_admins"]
    assert "alexander" in pull.data["gate"]["waiting_people"]


# ---- the screens -----------------------------------------------------------------------


class Files:
    def __init__(self, files: dict[tuple[str, str], str]) -> None:
        self.files = files
        self.reads: list[tuple[str, str, str]] = []

    async def __call__(self, repo: str, path: str, ref: str) -> str | None:
        self.reads.append((repo, path, ref))
        return self.files.get((path, ref))


def ui(pool: Pool, files: Files | None) -> httpx.AsyncClient:
    app = create_app(pool, repos=[REPO], read_file=files)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_the_editor_previews_then_proposes(pool: Pool) -> None:
    policy = TEMPLATE.replace('["you"]', '["alexander"]')
    files = Files({(POLICY_PATH, "main"): policy})
    async with ui(pool, files) as client:
        csrf = await as_user(pool, client, "alexander", admin=True)
        page = (await client.get("/admin/policy")).text
        assert 'name="roles.factory_admins" value="alexander"' in page
        assert "The repo has no <code>.factory/config.yaml</code>" in page
        assert 'name="limits.max_critic_rounds" value="2"' in page
        state = {"csrf_token": csrf, "repo": REPO, "original_policy": policy,
                 "original_config": CONFIG, "base_policy": base_hash(policy),
                 "base_config": ""}  # fmt: skip
        form = form_values(policy, CONFIG) | {"limits.max_review_rounds": "4", "mode": "form"}
        preview = (await client.post("/admin/policy/preview", data=state | form)).text
        assert (
            "What changes" in preview and "<code>limits.max_review_rounds</code>: 3 → 4" in preview
        )
        assert 'action="/admin/policy/propose"' in preview and "Open pull request" in preview

        bad = form | {"roles.factory_admins": "ghost"}
        refused = (await client.post("/admin/policy/preview", data=state | bad)).text
        assert "no active user &#39;ghost&#39; in the factory" in refused
        assert 'action="/admin/policy/propose"' not in refused

        new_policy = policy.replace("max_review_rounds: 3", "max_review_rounds: 4")
        done = await client.post("/admin/policy/propose", data=state | {
            "policy_text": new_policy, "config_text": CONFIG, "note": "Faster"})  # fmt: skip
        assert done.status_code == 303 and done.headers["location"].endswith("queued=1")
        (queued,) = await JobQueue(pool).list()
        assert queued.kind == "policy.propose" and queued.payload == {
            "repo": REPO, "by": "alexander", "files": {POLICY_PATH: new_policy},
            "base": {POLICY_PATH: content_hash(policy)}, "note": "Faster"}  # fmt: skip
        assert "Opening the pull request" in (await client.get(done.headers["location"])).text

        yaml_mode = state | {"mode": "yaml", "policy_text": "roles: [", "config_text": CONFIG}
        broken = (await client.post("/admin/policy/preview", data=yaml_mode)).text
        assert "policy.yaml isn&#39;t valid YAML" in broken
        rejected = await client.post("/admin/policy/propose", data=yaml_mode)
        assert rejected.status_code == 400


async def test_only_admins_edit_the_policy_and_it_needs_the_server(pool: Pool) -> None:
    async with ui(pool, None) as client:
        await as_user(pool, client, "alexander", admin=True)
        assert "works while <code>sf serve</code> runs" in (await client.get("/admin/policy")).text
        await UserStore(pool).create("dana", "correct horse battery")
    async with ui(pool, Files({})) as client:
        csrf = await as_user(pool, client, "erin")
        assert (await client.get("/admin/policy")).status_code == 403
        denied = await client.post("/admin/policy/propose", data={"csrf_token": csrf, "repo": REPO})
        assert denied.status_code == 403
