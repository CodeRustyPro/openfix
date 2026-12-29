# Notes for agents

Read this first, then [the roadmap](docs/ROADMAP.md). Before suggesting a product idea, check [what we already tested](docs/product-research.md). Update it when you decide something, or lose time to something the next agent could avoid. Keep it short: git history already records what changed.

## Where things are

There are two separate paths:

| Path | Files | State |
|---|---|---|
| Real repositories in gVisor | `known_fix.py`, `attempt.py`, `container.py`, `supervisor/task.go`, `tasks/` | Active |
| Small functions in WebAssembly | `engine.py`, `sandbox.py`, `verification.py`, `demo.py`, `controls.py`, `evaluation.py`, `supervisor/replay.go` | Demo only. Don't extend it |

`model.py`, `model_budget.py`, `audit.py` and `domain.py` serve both.

`openfix/agent.py` is not here yet. The maintainer is writing it and its tests, so don't create either file. `attempt.py` calls it as `run_agent(model, box, issue)`, where `box` takes one shell command.

## Rules

- Make no paid model calls, and don't start the workflow's `agent` job, unless the maintainer says so.
- Work on `v1-rebuild`. Don't push to `main`.
- The agent under test must never see the known fix or the new tests.
- Don't run repository code as root, give it network access or loosen the container to make a task pass. Skip the task and record why.
- Passing our own tests doesn't show that OpenFix helps anyone. Say what was measured, on what, and what wasn't.

## Checks

[CONTRIBUTING.md](CONTRIBUTING.md) has the commands. gVisor needs Linux, so those tests are skipped on a Mac. Run them in CI on your branch:

```bash
gh workflow run openfix.yml --ref BRANCH -f job=known-fix -f task=TASK_ID
```

`TASK_ID` is a file name in `tasks/` without `.json`. The job runs the task's tests before and after its known fix.

## Things that cost time

- **`dmesg` fails in gVisor:** Docker's default seccomp profile blocks it, not file permissions. Only the probe container runs with `seccomp=unconfined`.
- **A task fails in 0.1 seconds:** suspect the setup first. `uv` stops if it can't write to its cache, which looked like three broken tasks.
- **Files in an image's `/tmp` disappear:** the container mounts an empty `/tmp` over them.
- **Two result formats:** older SWE-rebench tasks print a `pytest -rA` summary, and newer ones print JUnit XML. `known_fix.statuses` reads both.
- **SWE-bench images keep Python in `/opt/miniconda3/envs/testbed/bin`**, not `/opt/conda`. Some published patches also lack the final newline that `git apply` needs.
- **Harbor Hub returns 200 for datasets that don't exist:** compare the page contents.
- **New workflow files can't be started by hand** until they are on `main`. Add a job to `openfix.yml` instead.
- **A passing grade can be faked:** a patch that adds a `conftest.py` can turn failures into passes. `attempt.py` reports "needs review" when a change touches tests or pytest configuration.
