"""Let the agent work on one task, then grade its change with tests it never saw."""

import argparse
import json
import os
import sys
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .audit import atomic
from .container import Container
from .domain import Refused, digest, encode, sha
from .known_fix import Task, check_image, problems, run_tests, statuses
from .model import DeepSeek, Gateway, ModelError

type Chat = Callable[[list[dict[str, str]]], str]

# A killed command can leave a lock behind. New files count as part of the change.
DIFF = """rm -f .git/index.lock
git add --all 2>/dev/null && git diff --cached --binary "$1" 2>/dev/null"""


def solve(
    supervisor: str,
    image: str,
    task: Task,
    gateway: Gateway,
    run_agent: Callable[[Container, Chat, str], object],
    out: Path,
) -> str | None:
    """Save the conversation and the diff, even if the agent stops early. Return why it stopped."""

    def save(messages: list[dict[str, str]]) -> None:
        text = json.dumps(messages, indent=2, ensure_ascii=False)
        atomic(out / "history.json", text.encode(errors="replace"))

    def chat(messages: list[dict[str, str]]) -> str:
        save(messages)
        reply = gateway.chat(messages)
        save([*messages, {"role": "assistant", "content": reply}])
        return reply

    stopped = None
    with Container(supervisor, image) as container:
        check_image(container, task)
        try:
            run_agent(container, chat, task.issue)
        except (ModelError, Refused) as error:
            stopped = str(error)
        finally:
            atomic(out / "usage.json", encode(gateway.usage()))
        diff = container.run("sh", "-c", DIFF, "sh", task.base_commit)
    if diff.exit_code or diff.timed_out or diff.truncated:
        raise Refused(f"The change could not be saved. The agent stopped because: {stopped}")
    atomic(out / "change.diff", diff.output.encode())
    return stopped


def grade(supervisor: str, image: str, task: Task, out: Path) -> list[str]:
    change = (out / "change.diff").read_bytes()
    done = run_tests(supervisor, image, task, change.decode())
    print(done.output, flush=True)
    atomic(out / "after.log", done.output.encode())
    results = statuses(done.output)
    wrong = problems("after", results, task.fixed)
    record = {
        "task": task.id,
        "task_sha256": digest(task.model_dump()),
        "image": image,
        "change_sha256": sha(change),
        "fixed": not wrong,
        "problems": wrong,
        "results": results,
    }
    atomic(out / "result.json", encode(record))
    return wrong


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m openfix.attempt", description=__doc__)
    parser.add_argument("action", choices=["solve", "grade"])
    parser.add_argument("task", type=Path)
    parser.add_argument("--image", required=True, help="built from supervisor/task.Dockerfile")
    parser.add_argument("--supervisor", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget", type=Decimal, default=Decimal("0.50"), help="USD for this run")
    parser.add_argument("--ledger", type=Path, default=Path(".openfix/runs.sqlite"))
    parser.add_argument("--allow-paid", action="store_true", help="allow paid DeepSeek calls")
    args = parser.parse_args()
    task = Task.model_validate_json(args.task.read_bytes())
    args.out.mkdir(parents=True, exist_ok=True)

    if args.action == "grade":
        wrong = grade(args.supervisor, args.image, task, args.out)
        print("\n".join(wrong) or f"Fixed: every listed test in {task.id} passes.")
        return bool(wrong)

    if not args.allow_paid:
        raise Refused("Solving makes paid DeepSeek calls. Pass --allow-paid to accept the cost.")
    from .agent import run_agent  # pyright: ignore[reportMissingImports]

    args.ledger.parent.mkdir(parents=True, exist_ok=True)
    provider = DeepSeek(os.environ.get("DEEPSEEK_API_KEY", ""))
    gateway = Gateway(provider, args.ledger, uuid4().hex, args.budget)
    stopped = solve(args.supervisor, args.image, task, gateway, run_agent, args.out)
    cost = sum(Decimal(call["cost_usd"]) for call in gateway.usage())
    print((args.out / "change.diff").read_text(errors="replace") or "The agent changed nothing.")
    print(f"{len(gateway.usage())} model calls, ${cost}. Stopped early: {stopped or 'no'}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ModelError, Refused) as error:
        sys.exit(f"OpenFix stopped. {error}")
