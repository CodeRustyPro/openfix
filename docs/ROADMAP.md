# Roadmap

**Goal:** Take an issue from a real Python repo, reproduce it, fix it, and open a draft PR with evidence. Prove it on recent real issues.

## Milestones

1. **Known fixes checked.** All [five pilot tasks](../tasks/README.md) passed their known-fix checks in gVisor with no network.
2. **Agent loop checked with scripted replies.** On [Param #1117](https://github.com/CodeRustyPro/openfix/actions/runs/52564930718), a reproduction failed before the edit and passed afterward. A fresh container passed both target tests and all 94 listed regression tests. The script supplied the repair. This debugging task stays outside the pilot.
3. **Run the [five preselected issues](../tasks/README.md) with DeepSeek.** The maintainer must approve paid runs.
4. **Evidence and one live draft PR.**
5. **10–20 issues, with and without reproduction,** to measure whether reproducing first helps.

## Rule

No new hardening before milestone 3 is done.

Known risks stay documented in [the architecture guide](../OPENFIX_ARCHITECTURE.md#remaining-risk-existing-test-results-can-be-faked). The WebAssembly path stays as the demo and is not extended.
