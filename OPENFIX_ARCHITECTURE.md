# OpenFix architecture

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

**The sandbox does not decide whether a test passed.** Repository code could print a fake "passed". The verifier also calls the function separately, without telling the sandbox the expected answer, and compares the result outside. Both must agree.

**The model writes data and one function body.** It never writes test code, runs commands or chooses files. OpenFix generates the test from the model's example. A syntax tree comparison refuses changes outside the authorized function.

**Approval covers exact bytes.** It binds the run, the authorization, the resulting files, the manifest and the archive. A change to any of them withdraws it.

**Publishing never generates anything.** The broker sends files from the approved bundle. If a response is lost, a retry finds and checks the existing branch and draft.

**Uncertain costs count in full.** A call's maximum cost is reserved before it is sent, and stays reserved if the outcome is unknown.

## Known limits

- The pilot accepts only standard library code and functions that exchange JSON values.
- A crash during `solve` leaves that run unfinished. A new label event starts another.
- Signed checkpoints detect tampering only while the trust directory stays out of the attacker's reach.
- WebAssembly isolation depends on Wasmtime. For untrusted bundles, add the [gVisor layer](docs/replay.md#in-a-gvisor-container).
