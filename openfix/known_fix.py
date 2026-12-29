"""Run a real task's tests before and after its known fix, each in its own container."""

import argparse
import sys
from pathlib import Path

from .audit import atomic
from .container import Completed, Container
from .domain import Record, Refused, digest, encode

STATUSES = {"PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS"}


class Task(Record):
    id: str
    source: str
    license: str
    base_image: str
    base_commit: str
    test_command: list[str]
    fail_to_pass: list[str]
    pass_to_pass: list[str]
    test_patch: str
    fix: str


def statuses(output: str) -> dict[str, str]:
    """Read the summary that `pytest -rA` prints last."""
    _, header, summary = output.rpartition("short test summary info")
    found = {}
    for line in summary.splitlines() if header else []:
        status, _, test = line.partition(" ")
        if status in STATUSES:
            found[test if status == "PASSED" else test.split(" - ")[0]] = status
    return found


def problems(task: Task, before: dict[str, str], after: dict[str, str]) -> list[str]:
    wanted = [(test, "before", before, "FAILED") for test in task.fail_to_pass]
    wanted += [(test, "before", before, "PASSED") for test in task.pass_to_pass]
    wanted += [(test, "after", after, "PASSED") for test in task.fail_to_pass + task.pass_to_pass]
    return [
        f"{when} the fix, {test} should be {status} but was {results.get(test, 'missing')}"
        for test, when, results, status in wanted
        if results.get(test) != status
    ]


def attempt(supervisor: str, image: str, task: Task, patches: list[str]) -> Completed:
    with Container(supervisor, image) as container:
        head = container.run("git", "rev-parse", "HEAD")
        if head.output.strip() != task.base_commit:
            raise Refused(f"The image does not hold the expected commit: {head.output.strip()}")
        for patch in patches:
            applied = container.run("git", "apply", "-", stdin=patch)
            if applied.exit_code:
                raise Refused(f"A patch does not apply: {applied.output.strip()}")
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
    for when, patches in (("before", [task.test_patch]), ("after", [task.test_patch, task.fix])):
        done = attempt(args.supervisor, args.image, task, patches)
        atomic(args.out / f"{when}.log", done.output.encode())
        results[when] = statuses(done.output)
        print(f"===== {when} the known fix: exit {done.exit_code}, {done.seconds:.1f}s")
        print(done.output, flush=True)
    wrong = problems(task, results["before"], results["after"])
    record = {
        "task": task.id,
        "task_sha256": digest(task.model_dump()),
        "base_image": task.base_image,
        "image": args.image,
        "problems": wrong,
        **results,
    }
    atomic(args.out / "result.json", encode(record))
    expected = set(task.fail_to_pass + task.pass_to_pass)
    print(
        f"===== {task.id}: {len(task.fail_to_pass)} target and {len(task.pass_to_pass)} other tests"
    )
    for test in sorted((results["before"].keys() | results["after"].keys()) - expected):
        print("Not in the task's lists:", test)
    print("\n".join(wrong) or "Every listed test did what the task says it should.")
    return bool(wrong)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Refused as error:
        sys.exit(f"OpenFix stopped. {error}")
