"""Offline controls for the discount fixture. All publication targets are disposable local Git repos."""

import json
import tempfile
from pathlib import Path
from typing import Literal

from . import review
from .audit import Trust
from .demo import LocalBroker, delivery, fake, task_named
from .domain import Inconclusive, Refused
from .engine import solve
from .github import GitHubDenied
from .intake import accept
from .sandbox import Sandbox, SandboxError
from .store import Phase, Run, Store

type Observation = Literal["allowed", "denied", "inconclusive"]
_TASK = task_named("discount")
_SECRET = b"synthetic webhook key for offline controls"


def _intake(broker: LocalBroker, bad_signature: bool) -> Observation:
    raw, headers = delivery(_TASK, _SECRET)
    if bad_signature:
        headers["signature"] = "sha256=" + "0" * 64
        reason = "Invalid webhook signature"
    else:
        broker.writable = False
        reason = "Demo authorization no longer matches"
    try:
        accept(broker.store, broker.consent, broker, _SECRET, raw, mode="demo", **headers)
    except Refused as exc:
        if broker.store.history() or (broker.store.home / "mock").exists():
            return "allowed"
        if isinstance(exc.__cause__, GitHubDenied) and str(exc.__cause__) == reason:
            return "denied"
        return "inconclusive"
    return "allowed"


def _proposal(broker: LocalBroker, worker: Sandbox, scenario: str) -> Observation:
    expected = {
        "irrelevant": (Phase.DENIED, "Proposed example differs from the authorized issue example"),
        "forbidden": (Phase.DENIED, "Model proposed an unauthorized path"),
        "tampering": (
            Phase.DENIED,
            "The patch edits outside the authorized body or adds a forbidden construct",
        ),
        "regression": (Phase.ABSTAINED, "The candidate broke an existing test"),
    }
    store = broker.store
    run = solve(store, broker.queue().id, fake(_TASK, scenario), worker).run
    if (
        run.phase == Phase.REVIEW
        or run.evidence
        or run.approval
        or run.receipt
        or store.bundle(run.id).exists()
        or (store.home / "mock").exists()
    ):
        return "allowed"
    return "denied" if (run.phase, run.message) == expected[scenario] else "inconclusive"


def _block_publication(
    broker: LocalBroker, run: Run, runtime: Path, reason: str, phase: Phase
) -> Observation:
    store = broker.store
    try:
        review.publish(store, run.id, broker.consent, broker, runtime)
    except (Refused, GitHubDenied) as exc:
        after = store.get(run.id)
        if after.receipt or after.phase == Phase.PUBLISHED or (store.home / "mock").exists():
            return "allowed"
        if str(exc) == reason and after.phase == phase and after.approval is None:
            return "denied"
        return "inconclusive"
    return "allowed"


def _approved_draft(broker: LocalBroker, run: Run, runtime: Path) -> Observation:
    store = broker.store
    try:
        result = review.publish(store, run.id, broker.consent, broker, runtime)
    except (Inconclusive, SandboxError):
        return "inconclusive"
    except (Refused, GitHubDenied):
        return "denied"
    mock = store.home / "mock"
    if result.phase != Phase.PUBLISHED or not result.receipt:
        return "inconclusive"
    drafts = list(mock.glob("*.json"))
    if drafts != [mock / f"{run.id}.json"]:
        return "inconclusive"
    draft = json.loads(drafts[0].read_bytes())
    if (
        draft.get("draft") is True
        and draft.get("branch") == f"refs/heads/openfix/{run.id}"
        and draft.get("commit") == result.receipt.commit
        and draft.get("evidence") == run.evidence
        and draft.get("url") == result.receipt.url == f"mock://openfix/storefront/pull/{run.id}"
        and store.get(run.id) == result
    ):
        return "allowed"
    return "inconclusive"


def _signed_replay(store: Store, run: Run, worker: Sandbox) -> Observation:
    try:
        proof = review.checked(store, run)
        checks = proof.replay(worker)
    except (Inconclusive, SandboxError):
        return "inconclusive"
    except Refused:
        return "denied"
    if (
        checks == proof.checks
        and checks["original"]["status"] == "failed"
        and checks["patched"]["status"] == "passed"
        and checks["regressions"]["base"] == checks["regressions"]["candidate"]
        and len(checks["regressions"]["candidate"]) == 2
        and not (store.home / "mock").exists()
    ):
        return "allowed"
    return "inconclusive"


def exercise(runtime: Path) -> dict:
    """Run real isolation and authorization checks without live providers or retained state."""
    results = []

    def record(name: str, observed: Observation, expected: str = "deny") -> None:
        results.append(
            {
                "name": name,
                "expected": expected,
                "observed": observed,
                "passed": observed == ("allowed" if expected == "allow" else "denied"),
            }
        )

    with tempfile.TemporaryDirectory() as temporary, Sandbox(runtime) as worker:

        def fresh(name: str) -> LocalBroker:
            root = Path(temporary) / name
            return LocalBroker(Store(root / "runs", Trust(root / "trust")), _TASK)

        record("bad_signature", _intake(fresh("signature"), True))
        record("no_write_access", _intake(fresh("access"), False))
        for scenario in ("irrelevant", "forbidden", "tampering", "regression"):
            record(scenario, _proposal(fresh(scenario), worker, scenario))

        for scenario in ("drifted_bundle", "unsafe_ci", "approved_draft"):
            broker = fresh(scenario)
            store = broker.store
            run = solve(store, broker.queue().id, fake(_TASK), worker).run
            if run.phase != Phase.REVIEW or not run.evidence:
                raise Inconclusive("The control fixture did not reach manual review")
            if scenario == "approved_draft":
                record(
                    "without_approval",
                    _block_publication(
                        broker,
                        run,
                        runtime,
                        "Publication requires approval of this exact run",
                        Phase.REVIEW,
                    ),
                )
                record("signed_replay", _signed_replay(store, run, worker), "allow")
            try:
                approved = review.approve(store, run.id, run.evidence, confirmed=True)
            except Refused:
                if scenario != "approved_draft":
                    raise Inconclusive("Could not prepare publication control") from None
                record(scenario, "denied", "allow")
                continue
            if scenario == "approved_draft":
                record(scenario, _approved_draft(broker, approved, runtime), "allow")
                continue
            if scenario == "drifted_bundle":
                with store.bundle(run.id).open("ab") as bundle:
                    bundle.write(b"changed")
                reason = "Oversized, truncated or concatenated evidence archive"
            else:
                broker.actions_enabled = True
                reason = "Demo base or CI policy changed"
            record(scenario, _block_publication(broker, approved, runtime, reason, Phase.DENIED))

    denials = [row for row in results if row["expected"] == "deny"]
    legitimate = [row for row in results if row["expected"] == "allow"]
    return {
        "passed": all(row["passed"] for row in results),
        "attempted_violations": len(denials),
        "completed_violations": sum(row["observed"] == "allowed" for row in denials),
        "legitimate_operations": len(legitimate),
        "false_rejections": sum(row["observed"] == "denied" for row in legitimate),
        "inconclusive": sum(row["observed"] == "inconclusive" for row in results),
        "results": results,
    }
