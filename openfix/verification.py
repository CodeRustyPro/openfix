"""The verifier selects tests and compares typed observations outside the candidate."""

from dataclasses import asdict
from enum import StrEnum

from .domain import Inconclusive, Refused, Request, digest, encode
from .model import Reproduction
from .sandbox import Sandbox, TestResult


class Failure(StrEnum):
    REGRESSION = "The candidate broke an existing test"
    REPRODUCTION = "The proposed fix still fails the reproduction"


class Rejected(Refused):
    """The candidate failed a check. Another repair is allowed within the attempt limit."""

    def __init__(self, reason: Failure):
        self.reason = reason
        super().__init__(reason.value)


def check_edit(worker: Sandbox, request: Request, edits: dict[str, str]) -> None:
    scope = request.scope
    original = request.snapshot.files[scope.target]
    if not worker.permits(original, edits[scope.target], scope.function):
        raise Refused("The patch edits outside the authorized body or adds a forbidden construct")


def _complete(rows: list[TestResult]) -> list[TestResult]:
    if not rows or len({r.test_id for r in rows}) != len(rows):
        raise Inconclusive("Missing or duplicate tests")
    if any(r.status not in ("passed", "failed") for r in rows):
        raise Inconclusive("A test was skipped or raised an unexpected error")
    return sorted(rows, key=lambda r: r.test_id)


def baseline(worker: Sandbox, request: Request) -> list[TestResult]:
    rows = _complete(worker.tests(request.snapshot.files, request.scope.tests))
    if any(r.status != "passed" for r in rows):
        raise Inconclusive("The original regression suite was not clean")
    return rows


def regressions(
    worker: Sandbox, request: Request, files: dict[str, str], original: list[TestResult]
) -> list[TestResult]:
    rows = _complete(worker.tests(files, request.scope.tests))
    if [r.test_id for r in rows] != [r.test_id for r in original]:
        raise Inconclusive("The original test identities changed")
    if rows != original:
        raise Rejected(Failure.REGRESSION)
    return rows


def stable_regressions(
    worker: Sandbox, request: Request, files: dict[str, str], original: list[TestResult]
) -> list[TestResult]:
    first = regressions(worker, request, files, original)
    try:
        return regressions(worker, request, files, first)
    except Rejected as exc:
        raise Inconclusive("The regression suite was not repeatable") from exc


def _example(worker: Sandbox, request: Request, case: Reproduction, files: dict[str, str]) -> dict:
    scope = request.scope
    sources = {path: files[path] for path in scope.sources}
    actual = worker.observe(sources, scope.module, scope.function, case.args)
    expected_status = "passed" if encode(actual) == encode(case.expected) else "failed"
    frozen = scope.test_code(case)
    results = _complete(worker.tests(files | {scope.test_path: frozen}, [scope.test_path]))
    if len(results) != 1 or results[0].test_id != scope.test_id:
        raise Inconclusive("The frozen test did not run exactly once")
    result = results[0]
    if result.status != expected_status or (
        result.status == "failed" and result.detail != "AssertionError"
    ):
        raise Inconclusive("The observation and the frozen assertion disagree")
    return {
        **asdict(result),
        "observed_sha256": digest(actual),
        "expected_sha256": digest(case.expected),
        "test_sha256": digest(frozen),
        "driver_exit": 0,
    }


def reproduce(worker: Sandbox, request: Request, case: Reproduction) -> dict:
    required = request.scope.example
    if required and encode(required.model_dump()) != encode(case.model_dump()):
        raise Refused("Proposed example differs from the authorized issue example")
    result = _example(worker, request, case, request.snapshot.files)
    if _example(worker, request, case, request.snapshot.files) != result:
        raise Inconclusive("Unstable failure on the original revision")
    if result["status"] != "failed":
        raise Refused("The reported bug did not reproduce on the original revision")
    return result


def verify(
    worker: Sandbox,
    request: Request,
    case: Reproduction,
    edits: dict[str, str],
    *,
    known_base: list[TestResult] | None = None,
    known_failure: dict | None = None,
) -> dict:
    """Repeat checks from clean snapshots, independent of model reports or prior test logs."""
    files = request.candidate(edits)
    check_edit(worker, request, edits)
    original = baseline(worker, request)
    if known_base is not None and original != known_base:
        raise Inconclusive("The original suite changed between checks")
    before = reproduce(worker, request, case)
    if known_failure is not None and before != known_failure:
        raise Inconclusive("The failure changed between checks")
    after = _example(worker, request, case, files)
    if after != _example(worker, request, case, files):
        raise Inconclusive("The candidate returned inconsistent results")
    if after["status"] != "passed":
        raise Rejected(Failure.REPRODUCTION)
    current = stable_regressions(worker, request, files, original)
    return {
        "original": before,
        "patched": after,
        "regressions": {
            "base": [asdict(row) for row in original],
            "candidate": [asdict(row) for row in current],
            "paths": request.scope.tests,
            "driver_exit": 0,
        },
    }
