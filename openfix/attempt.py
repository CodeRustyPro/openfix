"""Let the agent work on one task, then grade its change with tests it never saw."""

import argparse
import json
import os
import re
import sys
from collections.abc import Callable
from decimal import Decimal
from functools import partial
from pathlib import Path, PurePosixPath
from uuid import uuid4

from .agent import Box, Model, assistant_message, run_agent
from .audit import atomic
from .container import Container
from .domain import Refused, digest, encode, sha
from .known_fix import Task, check_image, problems, run_tests, statuses, test_files
from .model import FREE_MODELS, DeepSeek, FreeChat, Gateway, Message, ModelError, ToolCall

# A killed command can leave a lock behind. New files count as part of the change.
DIFF = """rm -f .git/index.lock
git add --all 2>/dev/null && git diff --cached --binary "$1" 2>/dev/null"""

# These files can change which tests run or what they report.
CONFIG = {"conftest.py", "tox.ini", "setup.cfg", "pyproject.toml"}
CONFIG |= {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}
TESTS = re.compile(r"(^|/)([^/]*_)?tests?/|(^|/)(test_[^/]*|([^/]*_)?tests?)\.py$")


def solve(
    supervisor: str,
    image: str,
    task: Task,
    gateway: Gateway,
    run_agent: Callable[[Model, Box, str], object],
    out: Path,
) -> str | None:
    """Save the conversation and the diff, even if the agent stops early. Return why it stopped."""

    def save(messages: list[Message]) -> None:
        text = json.dumps(messages, indent=2, ensure_ascii=False)
        atomic(out / "history.json", text.encode(errors="replace"))

    def chat(messages: list[Message]) -> str | ToolCall:
        save(messages)
        reply = gateway.chat(messages)
        save([*messages, assistant_message(reply)])
        return reply

    stopped = None
    with Container(supervisor, image) as container:
        check_image(container, task)
        try:
            run_agent(
                chat,
                lambda command: container.run("bash", "-c", command, timeout=120),
                task.issue,
            )
        except (ModelError, Refused) as error:
            stopped = str(error)
        finally:
            atomic(out / "usage.json", encode(gateway.usage()))
        diff = container.run("sh", "-c", DIFF, "sh", task.base_commit)
    if diff.exit_code or diff.timed_out or diff.truncated:
        raise Refused(f"The change could not be saved. The agent stopped because: {stopped}")
    atomic(out / "change.diff", diff.output.encode())
    return stopped


def needs_review(task: Task, change: str) -> list[str]:
    """Name the changed files that could affect the grade. A person must read those changes."""
    paths = set()
    for line in change.split("\n"):
        if line.startswith(("diff --git ", "--- ", "+++ ", "rename ", "copy ")):
            words = (word.strip('"') for word in line.split()[1:])
            paths |= {word[2:] if word.startswith(("a/", "b/")) else word for word in words}
    return sorted(
        path
        for path in paths
        if PurePosixPath(path).name in CONFIG or TESTS.search(path) or path in test_files(task)
    )


def grade(supervisor: str, image: str, task: Task, out: Path) -> tuple[str, list[str]]:
    """Return a verdict and the reasons for it."""
    change = (out / "change.diff").read_bytes()
    done = run_tests(supervisor, image, task, change.decode())
    print(done.output, flush=True)
    atomic(out / "after.log", done.output.encode())
    results = statuses(done.output)
    wrong = problems("after", results, task.fixed)
    if not change:
        wrong.append("The agent made no changes.")
    touched = needs_review(task, change.decode())
    verdict = "not fixed" if wrong else "needs review" if touched else "fixed"
    record = {
        "task": task.id,
        "task_sha256": digest(task.model_dump()),
        "image": image,
        "change_sha256": sha(change),
        "verdict": verdict,
        "problems": wrong,
        "needs_review": touched,
        "results": results,
    }
    atomic(out / "result.json", encode(record))
    return verdict, wrong or touched


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m openfix.attempt", description=__doc__)
    parser.add_argument("action", choices=["solve", "grade"])
    parser.add_argument("task", type=Path)
    parser.add_argument("--image", required=True, help="built from supervisor/task.Dockerfile")
    parser.add_argument("--supervisor", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget", type=Decimal, default=Decimal("0.50"), help="USD for DeepSeek")
    parser.add_argument("--ledger", type=Path, default=Path(".openfix/runs.sqlite"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--free",
        choices=FREE_MODELS,
        help="send public issue and shell output anonymously to Kilo",
    )
    mode.add_argument("--allow-paid", action="store_true", help="allow paid DeepSeek calls")
    args = parser.parse_args()
    task = Task.model_validate_json(args.task.read_bytes())
    args.out.mkdir(parents=True, exist_ok=True)

    if args.action == "grade":
        verdict, reasons = grade(args.supervisor, args.image, task, args.out)
        print(f"===== {task.id}: {verdict}")
        if verdict == "needs review":
            print("The listed tests pass, but the change touches files that can affect the grade:")
        print("\n".join(reasons))
        return verdict != "fixed"

    if args.free:
        provider, budget = FreeChat(args.free), Decimal(0)
    elif args.allow_paid:
        provider, budget = DeepSeek(os.environ.get("DEEPSEEK_API_KEY", "")), args.budget
    else:
        raise Refused("Choose --free for public tasks or --allow-paid for paid DeepSeek calls.")
    args.ledger.parent.mkdir(parents=True, exist_ok=True)
    gateway = Gateway(provider, args.ledger, uuid4().hex, budget)
    runner = partial(run_agent, tools=bool(args.free))
    stopped = solve(args.supervisor, args.image, task, gateway, runner, args.out)
    cost = sum(Decimal(call["cost_usd"]) for call in gateway.usage())
    print((args.out / "change.diff").read_text(errors="replace") or "The agent changed nothing.")
    print(f"{len(gateway.usage())} model calls, ${cost}. Stopped early: {stopped or 'no'}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ModelError, Refused) as error:
        sys.exit(f"OpenFix stopped. {error}")
