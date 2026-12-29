# Roadmap

**Goal:** Take an issue from a real Python repo, reproduce it, fix it, and open a draft PR with evidence. Prove it on recent real issues.

## Milestones

1. **One known fix.** Run one SWE-rebench task in gVisor with no network. Its tests fail before the known fix and pass after it. No model calls.
2. **Agent loop.**
3. **Five real issues** with DeepSeek, [chosen by a fixed rule](../tasks/README.md).
4. **Evidence and one live draft PR.**
5. **10–20 issues, with and without reproduction,** to measure whether reproducing first helps.

## Rule

No new hardening before milestone 3 is done.

Known risks stay documented in [the architecture guide](../OPENFIX_ARCHITECTURE.md#remaining-risk-existing-test-results-can-be-faked). The WebAssembly path stays as the demo and is not extended.
