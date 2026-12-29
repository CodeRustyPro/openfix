"""Approval and publication consume immutable evidence, never a model or issue selector."""

import hmac
from pathlib import Path

from . import evidence
from .demo import LocalBroker
from .domain import Consent, Refused, digest
from .engine import check_consent
from .github import GitHub, GitHubDenied, GitHubError
from .sandbox import Sandbox
from .store import Phase, Run, Store


def _invalidate(store: Store, run: Run, reason: str) -> None:
    store.update(
        run, Phase.DENIED, "approval invalidated", message=reason, facts={"reason": reason}
    )


def checked(store: Store, run: Run) -> evidence.Evidence:
    try:
        return evidence.for_run(store, run)
    except Refused:
        if run.phase in {Phase.REVIEW, Phase.APPROVED, Phase.PUBLISHING}:
            _invalidate(store, run, "Evidence changed or unavailable")
        raise


def approve(store: Store, run_id: str, manifest: str, confirmed: bool) -> Run:
    with store.exclusive(run_id):
        run = store.get(run_id)
        if run.phase != Phase.REVIEW:
            raise Refused("Only a run awaiting review can be approved")
        proof = checked(store, run)
        if (
            not confirmed
            or not manifest.isascii()
            or not hmac.compare_digest(manifest, proof.manifest)
        ):
            store.update(run, Phase.REVIEW, "approval refused")
            raise Refused("Confirm relevance and supply the exact reviewed manifest digest")
        binding = run.binding()
        return store.update(
            run,
            Phase.APPROVED,
            "maintainer confirmed relevance and patch",
            approval=binding,
            facts={"binding": binding, "manifest": manifest},
        )


def publish(
    store: Store,
    run_id: str,
    consent: Consent,
    broker: GitHub | LocalBroker,
    runtime: Path,
) -> Run:
    with store.exclusive(run_id):
        run = store.get(run_id)
        if run.phase == Phase.PUBLISHED:
            return run
        if run.phase not in {Phase.APPROVED, Phase.PUBLISHING}:
            raise Refused("Publication requires approval of this exact run")
        if (run.request.mode == "demo") != isinstance(broker, LocalBroker):
            raise Refused("The broker does not match the run mode")
        try:
            check_consent(run.request, digest(consent.model_dump()))
            if not consent.allow_draft or run.approval != run.binding():
                raise Refused("Draft publication is not authorized")
        except Refused as exc:
            _invalidate(store, run, str(exc))
            raise
        proof = checked(store, run)
        with Sandbox(runtime) as worker:
            proof.replay(worker)
        checked(store, run)
        count = len(proof.checks["regressions"]["candidate"])
        summary = (
            f"Verified against `{run.request.snapshot.base_sha}`. "
            f"The new test failed before the fix and passed after it. "
            f"All {count} original tests passed. Review relevance and untested behavior.\n\n"
            f"Obtain the signed bundle from the maintainer and replay with "
            f"`openfix verify {run.id}.tar.gz --digest {proof.manifest}`."
        )
        run = store.update(run, Phase.PUBLISHING, "rechecked approval and replayed evidence")
        snap = run.request.snapshot
        try:
            receipt = broker.publish(snap, run.id, proof.changes, proof.manifest, summary)
        except GitHubDenied as exc:
            _invalidate(store, run, str(exc))
            raise
        except GitHubError:
            store.update(run, Phase.PUBLISHING, "receipt uncertain, reconcile on retry")
            raise
        return store.update(
            run, Phase.PUBLISHED, "draft recorded", receipt=receipt, facts=receipt.model_dump()
        )
