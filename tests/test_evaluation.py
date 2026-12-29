import json
import os
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path

import pytest

from openfix import evaluation
from openfix.audit import Trust
from openfix.demo import fake
from openfix.domain import Refused, digest
from openfix.fixtures import CALIBRATION, PAIRED, Example
from openfix.model import FakeModel, Repair, Reproduction
from openfix.store import Phase, Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "home", Trust(tmp_path / "trust"))


@pytest.fixture
def runtime():
    if "OPENFIX_RUNTIME" not in os.environ:
        pytest.skip("Set OPENFIX_RUNTIME to the verified CPython WASI archive")
    return Path(os.environ["OPENFIX_RUNTIME"])


def test_setup_failure_retains_entire_calibration_selection(store):
    report = evaluation.evaluate(store, store.home / "missing.zip")
    arm = report["arms"]["reproduce"]
    assert arm["eligible"] == arm["setup_failures"] == 5
    assert arm["proposals"] == arm["graded"] == arm["abstentions"] == 0
    assert arm["failure_rate"] is arm["failure_rate_interval_95"] is None
    assert arm["cost_per_pass_usd"] is None
    assert report["paired"] is None
    assert store.history() == []
    path = Path(report["path"])
    assert json.loads(path.read_bytes()) == report
    protocol = json.loads((path.parent / "protocol.json").read_bytes())
    assert protocol["tasks"] == [
        {"id": task.slug, "sha256": digest(asdict(task))} for task in CALIBRATION
    ]
    assert {t["id"] for t in protocol["exclusions"]} == {task.slug for task in PAIRED}
    assert protocol["frozen_at"] and digest(protocol) == report["protocol_sha256"]


def test_two_task_comparison_distinguishes_abstention_from_a_bad_proposal(
    monkeypatch, store, runtime
):
    monkeypatch.setattr(evaluation, "PAIRED", PAIRED[:2])
    report = evaluation.evaluate(store, runtime, paired=True)
    assert "Scripted" in report["note"]
    baseline = report["arms"]["baseline"]
    checked = report["arms"]["reproduce"]
    assert baseline["eligible"] == checked["eligible"] == 2
    assert baseline["graded"] == baseline["proposals"] == 2
    assert baseline["failed"] == 1 and baseline["failure_rate"] == 0.5
    assert checked["graded"] == checked["passed"] == checked["abstentions"] == 1
    assert checked["reproduced"] == checked["reference_passed"] == 2
    assert checked["failure_rate"] == 0 and checked["coverage"] == 0.5
    assert report["paired"]["pass_rate"]["difference"] == 0
    assert report["paired"]["pass_rate"]["interval_95"] == [0, 0]
    assert report["paired"]["coverage"]["difference"] == -0.5
    assert report["paired"]["failure_rate"]["difference"] == -0.5
    assert len(store.history()) == 4
    for row in report["trials"]:
        run, events = store.audit(row["run_id"])
        assert run.request.consent_digest == report["protocol_sha256"]
        assert run.request.mode == "evaluation" and run.request.condition == row["condition"]
        assert run.phase in {Phase.GRADED, Phase.ABSTAINED}
        if run.phase == Phase.GRADED:
            assert events[-1]["facts"]["held_out"] == row["status"]
        with pytest.raises(Refused):
            run.binding()


def test_protocol_precedes_model_and_feedback_excludes_grading_inputs(monkeypatch, runtime, store):
    task = CALIBRATION[0]
    monkeypatch.setattr(evaluation, "PAIRED", (task,))
    seen = []

    class Observer(FakeModel):
        def complete(self, phase, messages):
            (protocol,) = (store.home / "evaluations").glob("*/protocol.json")
            assert json.loads(protocol.read_bytes())["repeats"] == 2
            system, user = messages
            view = json.loads(user["content"])
            assert view["sources"] == {"subject.py": task.source}
            assert set(view) <= {
                "issue",
                "module",
                "function",
                "sources",
                "example",
                "reproduction",
            }
            assert view["issue"] == {"title": task.title, "body": task.body, "number": task.number}
            assert task.reference not in system["content"]
            seen.append((phase, view))
            return super().complete(phase, messages)

    provider = Observer(
        Reproduction.model_validate(asdict(task.example)),
        [Repair(files={"subject.py": task.repair})],
    )
    report = evaluation.evaluate(store, runtime, paired=True, repeats=2, provider=provider)
    assert report["paired"]["tasks"] == 1 and report["paired"]["pairs"] == 2
    assert [row["condition"] for row in report["trials"]] == [
        "reproduce",
        "baseline",
        "baseline",
        "reproduce",
    ]
    assert len(seen) == 6
    assert seen[0][1] == seen[2][1]
    assert report["arms"]["baseline"]["passed"] == 2


def test_grading_error_counts_as_ungraded_and_keeps_reference_separate(monkeypatch, runtime, store):
    task = replace(CALIBRATION[0], held_out=[Example([], 0)], reference=CALIBRATION[0].source)
    monkeypatch.setattr(evaluation, "CALIBRATION", (task,))
    report = evaluation.evaluate(store, runtime)
    arm = report["arms"]["reproduce"]
    assert arm["proposals"] == arm["ungraded"] == arm["reference_failed"] == 1
    assert arm["graded"] == arm["failed"] == arm["setup_failures"] == 0
    assert arm["failure_rate"] is None


def test_regression_loss_survives_exhausted_retries(monkeypatch, runtime, store):
    task = CALIBRATION[0]
    monkeypatch.setattr(evaluation, "CALIBRATION", (task,))
    report = evaluation.evaluate(store, runtime, provider=fake(task, "regression"))
    arm = report["arms"]["reproduce"]
    assert arm["regression_losses"] == arm["abstentions"] == 1
    assert arm["proposals"] == 0
    assert report["trials"][0]["reference"] == "passed"


def test_invalid_configuration_creates_no_trials(store):
    with pytest.raises(Refused):
        evaluation.evaluate(store, Path("missing"), repeats=0)
    with pytest.raises(Refused):
        evaluation.evaluate(store, Path("missing"), budget=Decimal("NaN"))
    assert not (store.home / "evaluations").exists()
