"""Run frozen synthetic trials through the regular solver, with publication disabled."""

from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from random import Random
from time import monotonic
from uuid import uuid4

from . import engine
from .audit import atomic
from .demo import fake, scope_for, snapshot_for
from .domain import POLICY, Condition, Refused, Request, digest, encode
from .fixtures import CALIBRATION, PAIRED, Example, Fixture
from .model import FakeModel, Provider, usage_for
from .sandbox import RUNTIME_SHA256, Sandbox, SandboxError
from .store import Phase, Store, now
from .verification import Failure

_DRAWS = 2000


def _grade(worker: Sandbox, request: Request, sources: dict[str, str], cases: list[Example]) -> str:
    if not cases:
        return "ungraded"
    scope = request.scope
    try:
        results = [
            encode(worker.observe(sources, scope.module, scope.function, case.args))
            == encode(case.expected)
            for case in cases
        ]
    except (SandboxError, OSError):
        return "ungraded"
    return "passed" if all(results) else "failed"


def _trial(
    store: Store,
    worker: Sandbox | None,
    task: Fixture,
    condition: Condition,
    protocol_hash: str,
    provider: Provider,
    bucket: str,
    budget: Decimal,
) -> dict:
    if worker is None:
        return {"status": "setup_failed", "reason": "Runtime unavailable"}
    try:
        request = Request(
            mode="evaluation",
            condition=condition,
            snapshot=snapshot_for(task),
            scope=scope_for(task),
            consent_digest=protocol_hash,
        )
    except (Refused, OSError, ValueError):
        return {"status": "setup_failed", "reason": "Invalid fixture or source snapshot"}

    run = store.create(request)
    outcome = engine.solve(store, run.id, provider, worker, budget, bucket=bucket)
    run, events = store.audit(run.id)
    calls = usage_for(store.db, run.id)
    reproduced = outcome.case is not None
    reference = None
    if outcome.case is not None:
        frozen = Example(outcome.case.args, outcome.case.expected)
        reference = _grade(worker, request, {"subject.py": task.reference}, [frozen])

    status = run.phase.value
    if run.phase == Phase.PROPOSED:
        assert outcome.edits
        candidate = request.candidate(outcome.edits)
        sources = {path: candidate[path] for path in request.scope.sources}
        status = _grade(worker, request, sources, task.held_out)
        run = store.update(
            run,
            Phase.GRADED,
            "offline grade",
            facts={"held_out": status, "reference": reference, "protocol": protocol_hash},
        )
    elif run.phase == Phase.INCONCLUSIVE and not any(
        event["action"] == "clean baseline" for event in events
    ):
        status = "setup_failed"
    return {
        "run_id": run.id,
        "phase": run.phase.value,
        "status": status,
        "reason": run.message,
        "reproduced": reproduced,
        "reference": reference,
        "regression_loss": any(
            event["facts"].get("rejection") == Failure.REGRESSION.name for event in events
        ),
        "model_error": any(call["status"] in ("invalid", "uncertain") for call in calls),
        "budget_exceeded": any(call["status"] == "budget_exceeded" for call in calls),
        "cost_usd": format(sum(Decimal(call["cost_usd"]) for call in calls), "f"),
        "calls": calls,
    }


def _rates(counts: Counter) -> dict:
    eligible = counts.total()
    graded = counts["passed"] + counts["failed"]
    return {
        "coverage": (graded + counts["ungraded"]) / eligible if eligible else None,
        "pass_rate": counts["passed"] / eligible if eligible else None,
        "failure_rate": counts["failed"] / graded if graded else None,
    }


def _summary(rows: list[dict]) -> dict:
    counts = Counter(row["status"] for row in rows)
    graded = counts["passed"] + counts["failed"]
    cost = sum((Decimal(row.get("cost_usd", "0")) for row in rows), Decimal(0))
    return {
        "eligible": len(rows),
        "setup_failures": counts["setup_failed"],
        "proposals": graded + counts["ungraded"],
        "graded": graded,
        "passed": counts["passed"],
        "failed": counts["failed"],
        "ungraded": counts["ungraded"],
        "unresolved": len(rows) - counts["passed"],
        "abstentions": counts["abstained"],
        "denied": counts["denied"],
        "inconclusive": counts["inconclusive"],
        "model_errors": sum(row.get("model_error", False) for row in rows),
        "budget_exceeded": sum(row.get("budget_exceeded", False) for row in rows),
        "reproduced": sum(row.get("reproduced", False) for row in rows),
        "reference_passed": sum(row.get("reference") == "passed" for row in rows),
        "reference_failed": sum(row.get("reference") == "failed" for row in rows),
        "reference_ungraded": sum(row.get("reference") == "ungraded" for row in rows),
        "regression_losses": sum(row.get("regression_loss", False) for row in rows),
        "cost_usd": format(cost, "f"),
        "cost_per_pass_usd": float(cost / counts["passed"]) if counts["passed"] else None,
        "runtime_seconds": sum(row["runtime_seconds"] for row in rows),
        **_rates(counts),
    }


def _difference(arms: dict, key: str) -> float | None:
    first, second = arms["reproduce"][key], arms["baseline"][key]
    return None if first is None or second is None else first - second


def _uncertainty(rows: list[dict], arms: dict) -> dict | None:
    clusters = defaultdict(list)
    for row in rows:
        clusters[row["task"]].append(row)
    rng = Random(0)
    groups = list(clusters.values())
    draws = []
    for _ in range(_DRAWS):
        sample = rng.choices(groups, k=len(groups))
        draws.append(
            {
                arm: _rates(
                    Counter(
                        row["status"]
                        for group in sample
                        for row in group
                        if row["condition"] == arm
                    )
                )
                for arm in arms
            }
        )

    def interval(values: list) -> list[float] | None:
        valid = sorted(value for value in values if value is not None)
        if not valid:
            return None
        tail = len(valid) // 40
        return [valid[tail], valid[-1 - tail]]

    for name, summary in arms.items():
        summary["failure_rate_interval_95"] = interval([d[name]["failure_rate"] for d in draws])
    if "baseline" not in arms:
        return None
    result: dict = {"tasks": len(groups), "pairs": len(rows) // 2}
    for key in ("coverage", "pass_rate", "failure_rate"):
        values = [_difference(draw, key) for draw in draws]
        result[key] = {
            "difference": _difference(arms, key),
            "interval_95": interval(values),
            "defined_draws": sum(value is not None for value in values),
        }
    return result


def evaluate(
    store: Store,
    runtime: Path,
    *,
    paired: bool = False,
    repeats: int = 1,
    budget: Decimal = Decimal("0.5"),
    provider: Provider | None = None,
) -> dict:
    if repeats < 1 or not budget.is_finite() or budget < 0:
        raise Refused("Choose positive repeats and a finite nonnegative budget")
    started = monotonic()
    selected, excluded = (PAIRED, CALIBRATION) if paired else (CALIBRATION, PAIRED)
    conditions: tuple[Condition, ...] = ("reproduce", "baseline") if paired else ("reproduce",)
    bucket = "evaluation" if paired else "calibration"
    quote = provider.quote if provider is not None else FakeModel.quote
    protocol = {
        "frozen_at": now(),
        "policy": POLICY,
        "runtime_sha256": RUNTIME_SHA256,
        "provider": quote.provider,
        "model": quote.model,
        "conditions": list(conditions),
        "repeats": repeats,
        "bucket": bucket,
        "budget_per_run_usd": str(budget),
        "repair_attempts": engine.ATTEMPTS,
        "order": "Alternate the first arm by task index plus repeat index.",
        "selection": "All fixtures in the selected cohort. Hash canonical JSON of asdict(Fixture).",
        "tasks": [{"id": task.slug, "sha256": digest(asdict(task))} for task in selected],
        "exclusions": [
            {"id": task.slug, "sha256": digest(asdict(task)), "reason": "Separate cohort"}
            for task in excluded
        ],
        "rates": (
            "Each selected task and repeat counts once per arm, including setup failures. "
            "Coverage and pass rate divide proposals and held-out passes by all eligible trials. "
            "Failure rate divides held-out failures by graded proposals. Undefined rates are null. "
            "Regression losses count runs with any rejected regression. Costs include pending holds."
        ),
        "uncertainty": (
            f"95% percentile intervals resample tasks with all repeats, {_DRAWS} draws, seed 0. "
            "Differences subtract baseline from reproduce. Omit draws with undefined denominators. "
            "Intervals describe variation across these fixtures and can collapse for identical results."
        ),
    }
    directory = store.home / "evaluations" / uuid4().hex
    directory.mkdir(parents=True)
    atomic(directory / "protocol.json", encode(protocol))
    protocol_hash = digest(protocol)
    rows = []
    with ExitStack() as stack:
        try:
            worker = stack.enter_context(Sandbox(runtime))
        except (SandboxError, OSError):
            worker = None
        for index, task in enumerate(selected):
            for repeat in range(repeats):
                order = conditions if (index + repeat) % 2 == 0 else conditions[::-1]
                for condition in order:
                    start = monotonic()
                    result = _trial(
                        store,
                        worker,
                        task,
                        condition,
                        protocol_hash,
                        fake(task) if provider is None else provider,
                        bucket,
                        budget,
                    )
                    row = {
                        "task": task.slug,
                        "repeat": repeat + 1,
                        "condition": condition,
                        "runtime_seconds": monotonic() - start,
                        **result,
                    }
                    rows.append(row)
                    atomic(directory / f"trial-{len(rows):04}.json", encode(row))

    arms = {
        condition: _summary([row for row in rows if row["condition"] == condition])
        for condition in conditions
    }
    comparison = _uncertainty(rows, arms)
    path = directory / "report.json"
    report = {
        "path": str(path),
        "protocol": protocol,
        "protocol_sha256": protocol_hash,
        "note": (
            "Scripted synthetic fixtures exercise the evaluator. These results do not measure model performance."
            if quote.provider == "fake"
            else "Synthetic issues with supplied examples. Results apply to this selection only."
        ),
        "arms": arms,
        "paired": comparison,
        "trials": rows,
        "runtime_seconds": monotonic() - started,
    }
    atomic(path, encode(report))
    return report
