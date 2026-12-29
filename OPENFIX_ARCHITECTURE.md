# OpenFix architecture

## Real repositories

Each [task](tasks/README.md) pins a repository image and a base commit. The Go supervisor starts a gVisor container with no network and runs commands as user 65534. Each command starts a new shell in the same working tree.

1. `known_fix.py` checks the task in two fresh containers. Each target must report `FAILED` before the published fix and `PASSED` afterward. Every listed regression test must pass both times. Missing and skipped targets invalidate the check.
2. `attempt.py solve` gives `agent.py` the issue, a chat function, and a shell function. The agent can send one Bash block per reply. It sees exit status, timeout information, and up to 12,000 characters of output. It has 30 replies, with the last reserved for `DONE`. The prompt asks for a reproduction before editing. Check the history to see whether it happened.
3. The host saves `history.json`, `usage.json`, and `change.diff`. On a budget or turn limit it still tries to save the partial change. The model key stays on the host. The ledger reserves each call's maximum cost before dispatch. Separate CI jobs have separate ledgers.
4. `attempt.py grade` applies the patch in a fresh container, excludes changes to the task's test files, and adds the held-out tests. It writes `after.log` and `result.json`. An empty diff or any listed test that fails to pass means `not fixed`. A passing change to tests or test configuration gets `needs review`. Otherwise the verdict is `fixed`.

The grade covers only the listed tests. A patch can still interfere with how tests report results. Read the diff and logs before relying on a grade. This path does not sign bundles or publish pull requests.

## WebAssembly demo

One Python service handles every run, whether it starts from the CLI, a GitHub webhook or the evaluator. SQLite holds the state. The model, the sandbox and GitHub each sit behind a separate boundary, and none of them can approve a change.

```text
issue label ──► intake ──► run record (SQLite + signed checkpoints)
                              │
                              ▼
                           engine ◄──► model gateway (holds the API key and budget)
                              │
                              ▼
                          verifier ◄──► sandbox (no keys, network or writable files)
                              │
                              ▼
                       signed bundle ──► replay on any machine
                              │
                       human approval
                              │
                              ▼
                       GitHub broker ──► one draft pull request
```

## Modules

| Module | Responsibility |
|---|---|
| `intake.py` | Receives webhooks, checks signatures and scope, ignores duplicates |
| `domain.py` | Consent, scope and request rules, including which paths may change |
| `store.py` | Allowed state changes, one signed history entry for each |
| `engine.py` | The repair loop, limited to two attempts |
| `model.py`, `model_budget.py` | Prompts, strict parsing of proposals, spending limits |
| `sandbox.py`, `_wasm_worker.py`, `_guest.py` | Runs Python in WebAssembly and checks every response |
| `verification.py` | Decides whether a bug reproduced and a fix passed |
| `patches.py` | Builds the diffs with Git and confirms they reapply exactly |
| `evidence.py`, `audit.py` | Signed bundles, signed history, replay |
| `review.py` | Approval and publication |
| `github.py` | GitHub App requests, limited to one repository |
| `demo.py`, `fixtures.py`, `controls.py`, `evaluation.py` | Mock broker, synthetic bugs, refusal checks and trials |
| `supervisor/` | Go program that replays a bundle on another machine |

## Run states

```text
queued → baseline → reproducing → repairing ⇄ verifying → review → approved → publishing → published
```

A run can also end as `denied` (a rule was broken), `inconclusive` (a check could not be trusted) or `abstained` (no verified fix). Evaluation runs end as `graded` and can never be published.

## Decisions that matter for safety

**The sandbox does not decide whether the new test passed.** Repository code could fake that result. The verifier also calls the function separately, without telling the sandbox the expected answer, and compares the result outside. Both must agree. The existing tests do not have this protection yet. See [the remaining risk](#remaining-risk-existing-test-results-can-be-faked).

**The model writes data and one function body.** It never writes test code, runs commands or chooses files. OpenFix generates the test from the model's example. A syntax tree comparison refuses changes outside the authorized function. It also refuses a body that adds imports, attribute assignments, dunder names, `setattr`, `exec`, `eval` or `globals` that the original body did not have.

**Approval covers exact bytes.** It binds the run, the authorization, the resulting files, the manifest and the archive. A change to any of them withdraws it.

**Publishing never generates anything.** The broker sends files from the approved bundle. If a response is lost, a retry finds and checks the existing branch and draft.

**Uncertain costs count in full.** A call's maximum cost is reserved before it is sent, and stays reserved if the outcome is unknown.

## Remaining risk: existing test results can be faked

The existing tests run in the same Python process as the proposed fix, and that process reports which tests passed. A fix that interferes with `unittest`, or returns an object that claims to equal everything, can make a broken change look like a clean regression run.

The construct check above blocks the direct ways to do this. **It does not close the hole.** Python offers indirect routes, such as building a forbidden name from smaller strings, and we have confirmed that one of them still reaches review.

- **What is affected:** the regression results for existing tests, including the count shown at review and in the draft pull request. Replaying the bundle repeats the fake result, so it does not reveal the problem.
- **What is not affected:** the new test's result, which is compared outside the sandbox. The sandbox itself still has no network, credentials or writable files, and nothing is published without approval.
- **What to do for now:** read the implementation diff before approving. Be suspicious of a fix that creates classes, calls `type` or `getattr`, joins strings into names or treats particular inputs specially. Run the existing tests yourself before merging.

The way to close this is to judge existing tests outside the process that runs the proposed code. That work is parked, and its failing tests are on the `parked-comparison` branch.

## Known limits

- The pilot accepts only standard library code and functions that exchange JSON values.
- A crash during `solve` leaves that run unfinished. A new label event starts another.
- Signed checkpoints detect tampering only while the trust directory stays out of the attacker's reach.
- WebAssembly isolation depends on Wasmtime. For untrusted bundles, add the [gVisor layer](docs/replay.md#in-a-gvisor-container).
