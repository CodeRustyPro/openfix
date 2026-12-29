"""Run the same bounded repair loop for the CLI, webhook queue and offline evaluator."""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from . import evidence
from .domain import Inconclusive, Refused, Request, digest
from .model import BudgetExceeded, Declined, Gateway, ModelError, Provider, Reproduction
from .sandbox import Sandbox, SandboxError
from .store import Phase, Run, Store
from .verification import Rejected, baseline, check_edit, reproduce, stable_regressions, verify

ATTEMPTS = 2


@dataclass(frozen=True)
class Outcome:
    run: Run
    case: Reproduction | None = None
    edits: dict[str, str] | None = None


def _run(
    store: Store,
    run: Run,
    worker: Sandbox,
    model: Gateway,
) -> Outcome:
    request = run.request
    worker.probe()
    original = baseline(worker, request)
    checking = request.condition == "reproduce"
    run = store.update(
        run,
        Phase.REPRODUCING if checking else Phase.REPAIRING,
        "clean baseline",
        facts={"tests": len(original), "environment": digest(worker.environment)},
    )
    case = None
    failure = None
    view = request.view()
    if checking:
        case = model.reproduce(view)
        failure = reproduce(worker, request, case)
        view["reproduction"] = case.model_dump()
        run = store.update(
            run,
            Phase.REPAIRING,
            "frozen failing example",
            frozen=case,
            facts={"test": failure["test_sha256"], "status": failure["status"]},
        )

    for attempt in range(1, ATTEMPTS + 1):
        edits = model.repair(view).files
        candidate = request.candidate(edits)
        run = store.update(
            run,
            Phase.VERIFYING,
            "source edits accepted",
            facts={"attempt": attempt, "edits_sha256": digest(edits), "paths": sorted(edits)},
        )
        try:
            if case is None:
                check_edit(worker, request, edits)
                stable_regressions(worker, request, candidate, original)
            else:
                checks = verify(
                    worker,
                    request,
                    case,
                    edits,
                    known_base=original,
                    known_failure=failure,
                )
                if request.mode != "evaluation":
                    run = evidence.seal(
                        store,
                        run,
                        case,
                        edits,
                        checks,
                        model.usage(),
                        worker.environment,
                    )
                    return Outcome(run, case, edits)
            run = store.update(
                run,
                Phase.PROPOSED,
                "offline proposal sealed",
                facts={"candidate": digest(edits), "condition": request.condition},
            )
            return Outcome(run, case, edits)
        except Rejected as exc:
            if attempt == ATTEMPTS:
                run = store.update(
                    run,
                    Phase.ABSTAINED,
                    "no verified repair",
                    message=exc.reason.value,
                    facts={"rejection": exc.reason.name},
                )
                return Outcome(run, case)
            view["feedback"] = exc.reason.value
            view["previous_proposal"] = edits
            run = store.update(
                run, Phase.REPAIRING, "repair rejected", facts={"rejection": exc.reason.name}
            )
    raise AssertionError("Attempt limit must be positive")


def solve(
    store: Store,
    run_id: str,
    provider: Provider,
    runtime: Path | Sandbox,
    budget: Decimal = Decimal("0.50"),
    *,
    bucket: str = "pilot",
) -> Outcome:
    with store.exclusive(run_id):
        run = store.get(run_id)
        if run.phase != Phase.QUEUED:
            raise Refused("Only a queued run can be solved. Approval never regenerates a patch")
        run = store.update(
            run,
            Phase.BASELINE,
            "preparing isolated baseline",
            facts={"budget_usd": str(budget), "provider": provider.quote.provider},
        )
        try:
            gateway = Gateway(provider, store.db, run_id, budget, bucket=bucket)
            if isinstance(runtime, Path):
                with Sandbox(runtime) as worker:
                    return _run(store, run, worker, gateway)
            return _run(store, run, runtime, gateway)
        except (Inconclusive, SandboxError, OSError) as exc:
            phase, reason = (
                Phase.INCONCLUSIVE,
                str(exc) if not isinstance(exc, OSError) else "I/O failure",
            )
        except (Declined, BudgetExceeded) as exc:
            phase, reason = Phase.ABSTAINED, str(exc)
        except (Refused, ModelError) as exc:
            phase, reason = Phase.DENIED, str(exc)
        run = store.update(
            store.get(run_id),
            phase,
            "stopped",
            message=reason,
            facts={"reason": reason},
        )
        return Outcome(run, run.frozen)


def check_consent(request: Request, expected: str) -> None:
    if request.consent_digest != expected:
        raise Refused("Consent changed. A fresh authorization is required")
