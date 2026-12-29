# OpenFix

OpenFix fixes small Python bugs for maintainers who opt in, and gives them evidence they can check for themselves. It reproduces the reported failure as a test, proposes a fix, and seals both into a signed bundle. Anyone you trust with the source can replay that bundle on another machine. Nothing is published until you approve that exact bundle, and then only as a draft pull request.

**Status: 1.0.0 alpha.** The local demo runs end to end. The GitHub and DeepSeek adapters have only been tested against mocked HTTP, and the gVisor container has not been run yet. See [what has been tested](#what-has-been-tested).

## Try it

You need [uv](https://docs.astral.sh/uv/) and Git. The demo uses a scripted model and a local mock of GitHub, so it needs no keys and costs nothing.

```bash
git clone https://github.com/CodeRustyPro/openfix.git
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

## How a run works

1. **Authorize.** A maintainer with write access adds the `openfix:fix` label to an issue listed in the consent file.
2. **Reproduce.** The existing tests must pass. The model then proposes one failing example, as data rather than code. OpenFix turns it into a test and freezes it.
3. **Repair.** The model may change the body of one named function. Any other edit is refused.
4. **Verify.** Fresh sandboxes repeat the frozen test on the original and the fix, then rerun the existing tests. A skipped, flaky or missing test stops the run.
5. **Review.** You approve the digest of one signed bundle. If the bundle, issue, base commit or consent file changes, the approval no longer counts.
6. **Publish.** OpenFix replays the evidence, checks GitHub again and opens one draft pull request. It never merges, force-pushes or regenerates the fix.

Repository code runs only in CPython compiled to WebAssembly, with no network, no credentials and read-only files. If that sandbox is unavailable, OpenFix stops. [The architecture guide](OPENFIX_ARCHITECTURE.md) covers the details.

## What it can fix

OpenFix handles top-level functions that take and return JSON values, use only the standard library, and have `unittest` tests. The bug must produce a wrong return value. A function that raises an exception is reported as inconclusive.

A passing example does not prove a fix is right. In our own scripted evaluation, one incomplete fix passed its example and then failed a hidden check. Read the example and both diffs before you approve.

A deliberately deceptive fix can also fake the results of your existing tests. OpenFix blocks the direct ways to do this, but [not every way](OPENFIX_ARCHITECTURE.md#remaining-risk-existing-test-results-can-be-faked). Run those tests yourself before you merge.

## What has been tested

| Area | Tested how |
|---|---|
| Sandbox, evidence, approval, audit | Real sandboxed runs on an Apple Silicon Mac |
| Replay with a separate supervisor | Real runs through WebAssembly on the same Mac |
| Replay in a gVisor container | Fake Docker only. It needs a Linux host, and a manual CI job is ready to run |
| GitHub App and DeepSeek | Mocked HTTP only. No live requests or paid calls |
| Fix quality with a real model | Not measured. [The evaluation](docs/evaluation.md) uses scripted fixes |

## Guides

- [Connect a pilot repository](docs/pilot.md)
- [Replay evidence on another machine](docs/replay.md)
- [Evaluation method and results](docs/evaluation.md)
- [Architecture](OPENFIX_ARCHITECTURE.md)
- [Why v1 was designed this way](docs/openfix-v1-decision.md)
- [Contributing](CONTRIBUTING.md)

MIT licensed. See [LICENSE](LICENSE).
