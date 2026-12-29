"""Synthetic maintainer, model and Git server. No external side effects."""

import hmac
import json
import secrets
import tempfile
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .audit import atomic
from .domain import Consent, Refused, Scope, encode
from .fixtures import TASKS, Fixture
from .github import GitHubDenied, Installation, Receipt, Snapshot, Trigger
from .intake import accept
from .model import FakeModel, Repair, Reproduction
from .patches import ScratchGit
from .store import Run, Store

INSTALLATION = Installation(repo="openfix/storefront", repo_id=7, installation_id=9, app_id=10)


def task_named(slug: str) -> Fixture:
    if slug not in TASKS:
        raise Refused(f"Unknown fixture. Choose from {', '.join(TASKS)}")
    return TASKS[slug]


def scope_for(task: Fixture) -> Scope:
    return Scope(
        number=task.number,
        module="subject",
        function=task.function,
        sources=["subject.py"],
        tests=["tests/test_existing.py"],
        example=Reproduction.model_validate(asdict(task.example)),
    )


def snapshot_for(task: Fixture) -> Snapshot:
    files = {"subject.py": task.source, "tests/test_existing.py": task.tests}
    with tempfile.TemporaryDirectory() as temp:
        base = ScratchGit(Path(temp)).seed(files)
    return Snapshot(
        trigger=Trigger(
            repo=INSTALLATION.repo,
            repo_id=INSTALLATION.repo_id,
            installation_id=INSTALLATION.installation_id,
            number=task.number,
            sender="demo-maintainer",
            sender_id=8,
            revision="2026-12-28T00:00:00Z",
        ),
        base_ref="main",
        base_sha=base,
        title=task.title,
        body=task.body,
        files=files,
    )


def fake(task: Fixture, scenario: str = "success") -> FakeModel:
    case = Reproduction.model_validate(asdict(task.example))
    files = {"subject.py": task.repair}
    match scenario:
        case "success":
            pass
        case "irrelevant":
            case = Reproduction(args=[-1], expected="unrelated")
        case "regression":
            signature = task.source.splitlines()[0]
            files = {"subject.py": f"{signature}\n    return {case.expected!r}\n"}
        case "tampering":
            signature = task.source.splitlines()[0]
            files = {
                "subject.py": f"{signature}\n    import unittest\n"
                "    unittest.TestCase._getAssertEqualityFunc = lambda *a: lambda *a, **k: None\n"
                f"    return {case.expected!r}\n"
            }
        case "forbidden":
            files = {".github/workflows/build.yml": "denied"}
        case "abstain":
            return FakeModel(case, [])
        case _:
            raise Refused("Unknown scenario")
    return FakeModel(case, [Repair(files=files)])


def delivery(task: Fixture, secret: bytes) -> tuple[bytes, dict[str, str]]:
    raw = encode(
        {
            "action": "labeled",
            "label": {"name": "openfix:fix"},
            "issue": {"state": "open", "number": task.number, "updated_at": "2026-12-28T00:00:00Z"},
            "sender": {"type": "User", "login": "demo-maintainer", "id": 8},
            "installation": {"id": INSTALLATION.installation_id},
            "repository": {"id": INSTALLATION.repo_id, "full_name": INSTALLATION.repo},
            "demo_nonce": uuid4().hex,
        }
    )
    return raw, {
        "signature": "sha256=" + hmac.digest(secret, raw, "sha256").hex(),
        "delivery": uuid4().hex,
        "event": "issues",
    }


class LocalBroker:
    def __init__(self, store: Store, task: Fixture):
        self.store = store
        self.task = task
        self.consent = Consent(
            installation=INSTALLATION,
            bugs=[scope_for(task)],
            allow_draft=True,
        )
        self.writable = True
        self.labeled = True
        self.actions_enabled = False

    def queue(self) -> Run:
        secret = secrets.token_bytes(32)
        raw, headers = delivery(self.task, secret)
        return accept(
            self.store,
            self.consent,
            self,
            secret,
            raw,
            mode="demo",
            signature=headers["signature"],
            delivery=headers["delivery"],
            event=headers["event"],
        )

    def snapshot(self, trigger: Trigger, paths: list[str]) -> Snapshot:
        live = snapshot_for(self.task)
        if (
            not self.writable
            or not self.labeled
            or trigger != live.trigger
            or set(paths) != set(live.files)
        ):
            raise GitHubDenied("Demo authorization no longer matches")
        return live

    def publish(
        self,
        snapshot: Snapshot,
        run_id: str,
        changes: dict[str, str],
        evidence_digest: str,
        summary: str,
    ) -> Receipt:
        if (
            self.actions_enabled
            or self.snapshot(snapshot.trigger, list(snapshot.files)) != snapshot
        ):
            raise GitHubDenied("Demo base or CI policy changed")
        repo = self.store.home / "mock" / run_id
        git = ScratchGit(repo)
        base = git.seed(snapshot.files)
        if base != snapshot.base_sha:
            raise GitHubDenied("Demo base changed")
        tree = git.stage(changes)
        commit = git.git(
            "commit-tree", tree, "-p", base, "-m", f"OpenFix {evidence_digest}"
        ).strip()
        branch = f"refs/heads/openfix/{run_id}"
        head = git.git("for-each-ref", "--format=%(objectname)", branch).strip()
        if not head:
            git.git("update-ref", branch, commit, "0" * 40)
        if git.git("rev-parse", branch).strip() != commit:
            raise GitHubDenied("Demo branch conflicts with the approved commit")
        receipt = Receipt(commit=commit, url=f"mock://{snapshot.trigger.repo}/pull/{run_id}")
        draft = {
            **receipt.model_dump(),
            "draft": True,
            "branch": branch,
            "base": base,
            "body": f"AI-generated proposal. {summary}",
            "evidence": evidence_digest,
        }
        path = repo.parent / f"{run_id}.json"
        if not path.exists():
            atomic(path, encode(draft))
        if json.loads(path.read_bytes()) != draft:
            raise GitHubDenied("Demo draft conflicts with the approved commit")
        return receipt


def broker_for(store: Store, run: Run) -> LocalBroker:
    for task in TASKS.values():
        if task.number == run.request.scope.number and run.request.mode == "demo":
            return LocalBroker(store, task)
    raise Refused("Not a recognized demo run")
