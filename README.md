# OpenFix

OpenFix is an experimental Python bug fixer. On `v1-rebuild`, an agent works on an issue in a real repository inside gVisor. It can run the repository's existing tests. A fresh container adds the withheld tests and grades the saved diff against the task's list of tests. You can inspect the conversation, patch, and test results.

The [five pilot tasks](tasks/README.md) have passed their known-fix checks. We have yet to measure DeepSeek on those issues. Signed bundles and draft pull requests are still limited to the separate WebAssembly demo. See the [roadmap](docs/ROADMAP.md).

## Check a real repository without a model key

With GitHub Actions access, run this command from a checkout of this repository.

```bash
gh workflow run openfix.yml --ref v1-rebuild -f job=known-fix -f task=holoviz__param-1117
```

The job runs Param's tests before and after its published fix. It also runs the agent with scripted replies that reproduce the bug, edit the source, and repeat the reproduction. The grader checks that change in a fresh container. Download the `known-fix` artifact and compare `result.json` with `scripted-attempt/result.json`. [Read the grading rules](OPENFIX_ARCHITECTURE.md#real-repositories).

## Try the local WebAssembly demo

You need [uv](https://docs.astral.sh/uv/) and Git. The demo uses a scripted model and a local mock of GitHub, so it needs no keys and costs nothing.

```bash
git clone --branch v1-rebuild https://github.com/CodeRustyPro/openfix.git
cd openfix
uv sync
uv run openfix doctor --install-runtime   # downloads a pinned 16 MB Python runtime
uv run openfix demo
```

The demo shop should give 10% off orders of $100 or more, but charges full price at exactly $100. OpenFix prints a run ID and stops for review:

```text
OpenFix   /   REVIEW
Issue             openfix/storefront#42   Apply the discount at exactly $100
Reproduction      FAIL on base   →   PASS on candidate
Regressions       2/2 passed with matching test IDs
Changed files     subject.py, tests/test_openfix_42.py
```

Continue with the run ID and the manifest digest it printed:

```bash
uv run openfix review RUN_ID       # both diffs, every check, the policy and the cost
uv run openfix verify RUN_ID       # replay the evidence in a fresh sandbox
uv run openfix approve RUN_ID --digest MANIFEST --confirm-relevance
uv run openfix publish RUN_ID      # the demo writes a draft to a local Git repository
uv run openfix audit RUN_ID        # check the signed history
```

To see it refuse, run `uv run openfix demo --scenario irrelevant`, `forbidden`, `tampering`, `regression` or `abstain`.

## How a demo run works

1. **Authorize.** A maintainer with write access adds the `openfix:fix` label to an issue listed in the consent file.
2. **Reproduce.** The existing tests must pass. The model then proposes one failing example, as data rather than code. OpenFix turns it into a test and freezes it.
3. **Repair.** The model may change the body of one named function. Any other edit is refused.
4. **Verify.** Fresh sandboxes repeat the frozen test on the original and the fix, then rerun the existing tests. A skipped, flaky or missing test stops the run.
5. **Review.** You approve the digest of one signed bundle. If the bundle, issue, base commit or consent file changes, the approval no longer counts.
6. **Publish.** OpenFix replays the evidence, checks GitHub again and opens one draft pull request. It never merges, force-pushes or regenerates the fix.

The demo runs repository code in CPython compiled to WebAssembly, with no network, no credentials and read-only files. If that sandbox is unavailable, OpenFix stops. [The architecture guide](OPENFIX_ARCHITECTURE.md) covers the details.

## What the demo can fix

The demo handles top-level functions that take and return JSON values, use only the standard library, and have `unittest` tests. The bug must produce a wrong return value. A function that raises an exception is reported as inconclusive.

A passing example does not prove a fix is right. In our own scripted evaluation, one incomplete fix passed its example and then failed a hidden check. Read the example and both diffs before you approve.

A deliberately deceptive fix can also fake the results of your existing tests. OpenFix blocks the direct ways to do this, but [not every way](OPENFIX_ARCHITECTURE.md#remaining-risk-existing-test-results-can-be-faked). Run those tests yourself before you merge.

## What has been tested

| Area | Tested how |
|---|---|
| Real repository agent loop | [Param in gVisor](https://github.com/CodeRustyPro/openfix/actions/runs/52564930718) with scripted replies. Both targets and 94 listed regression tests passed. Seven unlisted tests skipped because NumPy or pandas was unavailable. |
| Demo sandbox, evidence, approval, audit | Real sandboxed runs on an Apple Silicon Mac |
| Replay with a separate supervisor | Real runs through WebAssembly on the same Mac |
| Replay in a gVisor container | Replay of a demo bundle on GitHub's Ubuntu 24.04 runner |
| GitHub App and DeepSeek | Mocked HTTP only. No live requests or paid calls |
| Fix quality with a real model | Not measured. [The evaluation](docs/evaluation.md) uses scripted fixes |

## Guides

- [Connect a repository to the WebAssembly demo](docs/pilot.md)
- [Replay evidence on another machine](docs/replay.md)
- [Evaluation method and results](docs/evaluation.md)
- [Architecture](OPENFIX_ARCHITECTURE.md)
- [Why v1 was designed this way](docs/openfix-v1-decision.md)
- [Contributing](CONTRIBUTING.md)

MIT licensed. See [LICENSE](LICENSE).
