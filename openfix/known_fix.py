"""Run a real task's tests before and after its known fix, each in its own container."""

import argparse
import re
import sys
from pathlib import Path

from .audit import atomic
from .container import Completed, Container
from .domain import Record, Refused, digest, encode

STATUSES = {"PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS"}
FAILURES = {"failure": "FAILED", "error": "ERROR", "skipped": "SKIPPED"}
CASE = re.compile(r"<testcase\b([^>]*)>(.*?)(?=<testcase\b|</testsuite>|\Z)", re.DOTALL)


class Task(Record):
    id: str
    source: str
    license: str
    base_image: str
    base_commit: str
    issue: str
    test_command: list[str]
    fail_to_pass: list[str]
    pass_to_pass: list[str]
    test_patch: str
    fix: str

    @property
    def fixed(self) -> dict[str, str]:
        return dict.fromkeys(self.fail_to_pass + self.pass_to_pass, "PASSED")


def _case(attributes: str, body: str) -> tuple[str, str]:
    # The benchmark names tests by these two attributes, without decoding XML escapes.
    named = dict(re.findall(r'(\w+)="([^"]*)"', attributes))
    found = [s for tag, s in FAILURES.items() if f"<{tag}" in body]
    return f"{named.get('classname', '')} {named.get('name', '')}".strip(), (found or ["PASSED"])[0]


def statuses(output: str) -> dict[str, str]:
    """Read JUnit XML if the command printed it, or else the summary `pytest -rA` prints last."""
    if cases := CASE.findall(output):
        return dict(_case(attributes, body) for attributes, body in cases)
    _, header, summary = output.rpartition("short test summary info")
    found = {}
    for line in summary.splitlines() if header else []:
        status, _, test = line.partition(" ")
        if status in STATUSES:
            found[test if status == "PASSED" else test.split(" - ")[0]] = status
    return found


def problems(when: str, results: dict[str, str], expected: dict[str, str]) -> list[str]:
    return [
        f"{when} the fix, {test} should be {status} but was {results.get(test, 'missing')}"
        for test, status in expected.items()
        if results.get(test) != status
    ]


def check_image(container: Container, task: Task) -> None:
    """The repository must be at the base commit and hold no commit that came after it."""
    head = container.run("git", "rev-parse", "HEAD").output.strip()
    if head != task.base_commit:
        raise Refused(f"The image does not hold the expected commit: {head}")
    count = (
        "git cat-file --batch-all-objects --batch-check='%(objecttype)' | grep -c '^commit$'"
        " && git rev-list --count HEAD"
    )
    commits = container.run("sh", "-c", count).output.split()
    if len(commits) != 2 or commits[0] != commits[1]:
        raise Refused("The image's git history may hold commits newer than the base commit")


def apply(container: Container, patch: str, *options: str) -> None:
    applied = container.run("git", "apply", *options, "-", stdin=patch)
    if applied.exit_code:
        raise Refused(f"A patch does not apply: {applied.output.strip()}")


def test_files(task: Task) -> set[str]:
    return {
        line[6:] for line in task.test_patch.splitlines() if line.startswith(("--- a/", "+++ b/"))
    }


def run_tests(supervisor: str, image: str, task: Task, fix: str = "") -> Completed:
    """Run the task's tests in a fresh container. The task's test files win over the fix's."""
    with Container(supervisor, image) as container:
        check_image(container, task)
        if fix:
            apply(container, fix, *(f"--exclude={path}" for path in sorted(test_files(task))))
        apply(container, task.test_patch)
        done = container.run(*task.test_command)
        if done.timed_out:
            raise Refused(f"The tests did not finish:\n{done.output}")
        return done


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m openfix.known_fix", description=__doc__)
    parser.add_argument("task", type=Path)
    parser.add_argument("--image", required=True, help="built from supervisor/task.Dockerfile")
    parser.add_argument("--supervisor", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    task = Task.model_validate_json(args.task.read_bytes())
    args.out.mkdir(parents=True, exist_ok=True)

    results = {}
    for when, fix in (("before", ""), ("after", task.fix)):
        done = run_tests(args.supervisor, args.image, task, fix)
        atomic(args.out / f"{when}.log", done.output.encode())
        results[when] = statuses(done.output)
        print(f"===== {when} the known fix: exit {done.exit_code}, {done.seconds:.1f}s")
        print(done.output, flush=True)
    wrong = problems("before", results["before"], dict.fromkeys(task.pass_to_pass, "PASSED"))
    wrong += [
        f"before the fix, {test} should not pass"
        for test in task.fail_to_pass
        if results["before"].get(test) == "PASSED"
    ]
    wrong += problems("after", results["after"], task.fixed)
    record = {
        "task": task.id,
        "task_sha256": digest(task.model_dump()),
        "base_image": task.base_image,
        "image": args.image,
        "problems": wrong,
        **results,
    }
    atomic(args.out / "result.json", encode(record))
    print(
        f"===== {task.id}: {len(task.fail_to_pass)} target and {len(task.pass_to_pass)} other tests"
    )
    for test in sorted((results["before"].keys() | results["after"].keys()) - task.fixed.keys()):
        print("Not in the task's lists:", test)
    print("\n".join(wrong) or "Every listed test did what the task says it should.")
    return bool(wrong)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Refused as error:
        sys.exit(f"OpenFix stopped. {error}")
