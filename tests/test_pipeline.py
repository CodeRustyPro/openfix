import gzip
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from openfix import demo, engine, evidence, review
from openfix.audit import Trust
from openfix.cli import app
from openfix.domain import Inconclusive, Refused, Scope, digest
from openfix.github import GitHubError
from openfix.model import FakeModel, Repair, Reproduction, usage_for
from openfix.sandbox import TestResult as Result
from openfix.store import Phase, Store

RUNTIME = os.environ.get("OPENFIX_RUNTIME")
live = pytest.mark.skipif(not RUNTIME, reason="provision the verified guest to exercise live runs")


@pytest.fixture
def demo_store(tmp_path):
    return Store(tmp_path / "home", Trust(tmp_path / "trust"))


@pytest.fixture
def broker(demo_store):
    return demo.LocalBroker(demo_store, demo.task_named("discount"))


class ScriptedObservations:
    """Deterministic worker outputs for orchestrator state tests. Guest code never runs here."""

    environment = {"runtime": "test-only"}

    def __init__(self, task):
        self.task = task

    def probe(self):
        pass

    def permits(self, original, candidate, function):
        return original == self.task.source and candidate == self.task.repair

    def observe(self, files, module, function, args):
        assert set(files) == {"subject.py"}
        return 100 if files["subject.py"] == self.task.source else 90

    def tests(self, files, paths):
        if paths == ["tests/test_existing.py"]:
            return [Result("tests.test_existing.ExistingTests.test_above_threshold", "passed")]
        scope = demo.scope_for(self.task)
        assert paths == [scope.test_path]
        if files["subject.py"] == self.task.source:
            return [Result(scope.test_id, "failed", "AssertionError")]
        return [Result(scope.test_id, "passed")]


def ready(broker):
    run = engine.solve(
        broker.store, broker.queue().id, demo.fake(broker.task), ScriptedObservations(broker.task)
    ).run
    assert run.phase == Phase.REVIEW
    return run


@pytest.mark.parametrize(
    "invalid",
    [
        "../subject.py",
        "/tmp/x.py",
        "a/../../secret.py",
        "a\\b.py",
        "tests/bad.py",
        "conftest.py",
        "pip-requirements.txt",
        "scripts/release.py",
        "setup.py",
        "test_other.py",
        "subject.PY",
        "test.py",
        "Subject.py",
        "code\n.py",
        ".github/publish.py",
    ],
)
def test_scope_rejects_unrelated_and_ambiguous_paths(invalid):
    data = demo.scope_for(demo.task_named("discount")).model_dump()
    data["sources"].append(invalid)
    with pytest.raises(ValueError):
        Scope.model_validate(data)


def test_no_runtime_is_not_success(broker, tmp_path):
    run = engine.solve(
        broker.store, broker.queue().id, demo.fake(broker.task), tmp_path / "missing"
    ).run
    assert run.phase == Phase.INCONCLUSIVE
    assert usage_for(broker.store.db, run.id) == []
    assert not broker.store.bundle(run.id).exists()


@pytest.mark.parametrize("bad", ["missing", "extra", "changed", "skipped", "error", "duplicate"])
def test_regression_contract_rejects_inconclusive_results(broker, bad):
    from openfix.verification import regressions

    run = broker.queue()
    original = [Result("test_original", "passed")]
    rows = {
        "missing": [],
        "extra": [*original, Result("other", "passed")],
        "changed": [Result("different", "passed")],
        "skipped": [Result("test_original", "skipped")],
        "error": [Result("test_original", "error")],
        "duplicate": original * 2,
    }

    class Worker:
        def tests(self, files, paths):
            return rows[bad]

    with pytest.raises(Inconclusive):
        regressions(Worker(), run.request, run.request.snapshot.files, original)


def test_inconsistent_base_observation_blocks_before_repair(broker):
    class Flaky(ScriptedObservations):
        observations = iter([100, 101])

        def observe(self, *args):
            return next(self.observations)

    store = broker.store
    run = engine.solve(store, broker.queue().id, demo.fake(broker.task), Flaky(broker.task)).run
    assert run.phase == Phase.INCONCLUSIVE
    assert [item["phase"] for item in usage_for(store.db, run.id)] == ["reproduce"]
    assert not store.bundle(run.id).exists()


def test_fixed_test_and_approval_bind_the_exact_bytes(broker):
    store = broker.store
    run = ready(broker)
    proof = evidence.for_run(store, run)
    assert proof.changes == {
        "subject.py": broker.task.repair,
        "tests/test_openfix_42.py": run.request.scope.test_code(proof.case),
    }
    assert proof.checks["original"]["status"] == "failed"
    assert proof.checks["patched"]["status"] == "passed"
    assert proof.checks["original"]["test_sha256"] == proof.checks["patched"]["test_sha256"]
    with pytest.raises(Refused):
        review.approve(store, run.id, "0" * 64, True)
    with pytest.raises(Refused):
        review.approve(store, run.id, run.evidence, False)
    assert store.get(run.id).approval is None
    approved = review.approve(store, run.id, proof.manifest, True)
    assert approved.approval == approved.binding()
    with pytest.raises(Refused):
        engine.solve(store, run.id, demo.fake(broker.task), ScriptedObservations(broker.task))
    assert len(usage_for(store.db, run.id)) == 2


@pytest.mark.parametrize(
    "artifact",
    [
        "implementation.patch",
        "reproduction.patch",
        "audit.jsonl",
        "source.json",
        "environment.json",
        "edits.json",
        "manifest.json",
        "verifier.pub",
        "original-test.log",
    ],
)
def test_substitution_blocks_even_previously_approved_draft(broker, artifact, tmp_path):
    store = broker.store
    run = ready(broker)
    review.approve(store, run.id, run.evidence, True)
    archive = store.bundle(run.id)
    files = evidence._files(archive.read_bytes())
    files[artifact] += b"tampered"
    archive.write_bytes(gzip.compress(evidence._archive(files)))
    with pytest.raises(Refused):
        review.publish(store, run.id, broker.consent, broker, tmp_path / "unreachable")
    denied = store.get(run.id)
    assert denied.phase == Phase.DENIED and denied.approval is None
    assert not (store.home / "mock").exists()


def test_rejects_foreign_trust_and_unsafe_tar_member(broker):
    run = ready(broker)
    path = broker.store.bundle(run.id)
    with pytest.raises(Refused, match="trusted"):
        evidence.read(path)
    with pytest.raises(Refused, match="signer"):
        evidence.read(path, public=bytes(32))
    path.write_bytes(gzip.compress(evidence._archive({"../payload": b"test"})))
    with pytest.raises(Refused, match="member"):
        evidence.read(path, expected=run.evidence)
    assert not (path.parent.parent / "payload").exists()


def test_change_to_policy_revokes_approval(broker, tmp_path):
    run = ready(broker)
    review.approve(broker.store, run.id, run.evidence, True)
    no_draft = broker.consent.model_copy(update={"allow_draft": False})
    with pytest.raises(Refused, match="Consent changed"):
        review.publish(broker.store, run.id, no_draft, broker, tmp_path / "missing")
    assert broker.store.get(run.id).approval is None


def test_fake_proposal_cannot_change_original_suite_or_workflow(broker):
    for path in ["tests/test_existing.py", ".github/workflows/build.yml", "other.py"]:
        provider = FakeModel(Reproduction(args=[100], expected=90), [Repair(files={path: "no"})])
        run = engine.solve(
            broker.store, broker.queue().id, provider, ScriptedObservations(broker.task)
        ).run
        assert run.phase == Phase.DENIED
        assert not broker.store.bundle(run.id).exists()


def test_inputs_never_reveal_secrets_to_provider_or_audit(broker):
    token = "dummy_" + "fixture_credential"
    task = replace(broker.task, body="secret=" + token)
    with pytest.raises(Refused, match="Delivery rejected") as denial:
        demo.LocalBroker(broker.store, task).queue()
    assert "credentials" in str(denial.value.__cause__)
    assert token.encode() not in broker.store.db.read_bytes()


def test_cli_explicit_gates_and_nonzero_failures(tmp_path):
    runner = CliRunner()
    prefix = ["--json", "--home", str(tmp_path / "home"), "--runtime", str(tmp_path / "missing")]
    result = runner.invoke(app, prefix + ["demo"])
    assert result.exit_code == 1, result.output
    data = json.loads(result.stdout)
    assert data["phase"] == "inconclusive"
    for command in [
        ["solve", "test/project#4"],
        ["publish", data["id"]],
        ["publish", data["id"], "--live"],
        ["doctor"],
        ["verify", data["id"]],
        ["review", "unknown"],
    ]:
        result = runner.invoke(app, prefix + command)
        assert result.exit_code == 1 and "error" in json.loads(result.stdout), result.output


@live
def test_fix_that_disables_assertions_never_reaches_review(broker):
    body = (
        "    import unittest\n"
        "    unittest.TestCase._getAssertEqualityFunc = lambda *a: lambda *a, **k: None\n"
        "    return 90\n"
    )
    forged = broker.task.source.splitlines(keepends=True)[0] + body
    provider = FakeModel(
        Reproduction(args=[100], expected=90), [Repair(files={"subject.py": forged})]
    )
    store = broker.store
    run = engine.solve(store, broker.queue().id, provider, Path(RUNTIME)).run
    assert run.phase == Phase.DENIED, evidence.for_run(store, run).checks["regressions"]
    assert not store.bundle(run.id).exists()


@live
def test_real_cli_replay_without_run_database_and_without_agent(tmp_path):
    runner = CliRunner()
    home = tmp_path / "workspace"
    args = ["--json", "--home", str(home), "--runtime", RUNTIME]
    result = runner.invoke(app, args + ["demo"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["phase"] == "review" and data["receipt"] is None
    assert data["checks"]["original"]["observed_sha256"] == digest(100)
    assert data["checks"]["patched"]["observed_sha256"] == digest(90)
    independent = tmp_path / "fresh"
    replay = runner.invoke(
        app,
        [
            "--json",
            "--home",
            str(independent),
            "--runtime",
            RUNTIME,
            "verify",
            data["bundle"],
            "--digest",
            data["manifest"],
        ],
    )
    assert replay.exit_code == 0 and json.loads(replay.stdout)["verified"], replay.output
    assert not independent.exists()


@live
def test_retry_reconciles_lost_receipt_without_repair_or_second_draft(broker, monkeypatch):
    store = broker.store
    runtime = Path(RUNTIME)
    run = engine.solve(store, broker.queue().id, demo.fake(broker.task), runtime).run
    approved = review.approve(store, run.id, run.evidence, True)
    actual = broker.publish

    def lose_response(*args):
        actual(*args)
        raise GitHubError("Simulated transport failure")

    monkeypatch.setattr(broker, "publish", lose_response)
    with pytest.raises(GitHubError):
        review.publish(store, run.id, broker.consent, broker, runtime)
    assert store.get(run.id).phase == Phase.PUBLISHING
    monkeypatch.setattr(broker, "publish", actual)
    result = review.publish(store, run.id, broker.consent, broker, runtime)
    assert result.receipt and result.phase == Phase.PUBLISHED
    assert result == review.publish(store, run.id, broker.consent, broker, runtime)
    assert len(usage_for(store.db, run.id)) == 2
    assert len(list((store.home / "mock").glob("*.json"))) == 1
    repository = store.home / "mock" / run.id
    for path, expected in evidence.for_run(store, approved).changes.items():
        actual_bytes = subprocess.check_output(
            ["git", "show", f"refs/heads/openfix/{run.id}:{path}"],
            cwd=repository,
        )
        assert actual_bytes == expected.encode()


def test_cannot_skip_reproduction_or_rebind_request(broker):
    queued = broker.queue()
    store = broker.store
    with pytest.raises(Refused):
        store.update(queued, Phase.BASELINE, "start", request=None)
    run = store.update(queued, Phase.BASELINE, "start")
    with pytest.raises(Refused):
        store.update(run, Phase.REPAIRING, "bypass")
    run = store.update(run, Phase.REPRODUCING, "baseline")
    with pytest.raises(Refused):
        store.update(run, Phase.REPAIRING, "no case")


def test_local_approval_covers_the_exact_archive_even_when_recompressed(broker, tmp_path):
    store = broker.store
    run = ready(broker)
    review.approve(store, run.id, run.evidence, True)
    path = store.bundle(run.id)
    original = path.read_bytes()
    path.write_bytes(gzip.compress(gzip.decompress(original), compresslevel=1, mtime=42))
    assert evidence.read(path, expected=run.evidence).change.tree == run.tree
    with pytest.raises(Refused):
        review.publish(store, run.id, broker.consent, broker, tmp_path / "unreachable")
    assert store.get(run.id).approval is None
    assert not (store.home / "mock").exists()
