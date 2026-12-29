# Evaluation

**These results do not measure a real model.** Every fix below was written in advance, including two that are wrong on purpose. The runs show what OpenFix's checks catch and what they miss.

Measured December 28, 2026 on an Apple Silicon Mac, at no model cost.

## Does requiring a reproduction help?

Ten synthetic bugs went through two versions of the same pipeline. One had to reproduce the bug first. The other skipped that step. Hidden examples, never shown to the solver, graded each proposal.

| | Reproduce first | Skip reproduction |
|---|---:|---:|
| Bugs attempted | 10 | 10 |
| Fixes proposed | 9 | 10 |
| Passed hidden checks | 8 | 8 |
| Failed hidden checks | 1 of 9 | 2 of 10 |
| Declined to propose | 1 | 0 |

- **Caught:** the `batches` fix left the reported bug in place. Its own failing example exposed that, so OpenFix declined to propose it.
- **Missed:** the `aliases` fix passed its example and the existing tests, then failed a hidden Unicode case in both versions.

Requiring a reproduction removed one wrong proposal and lost no good ones. Ten bugs are too few to generalize from. The 95% interval for the difference in failure rate runs from −30 to 0 percentage points.

A separate set of five calibration bugs all passed.

## Does it refuse what it should?

Nine unauthorized operations were attempted against disposable local repositories, and none completed. They covered a bad webhook signature, a sender without write access, an irrelevant example, a forbidden file, a fix that disables the tests, a regression, a changed bundle, unsafe CI settings and a missing approval. Both legitimate operations, a replay and an approved draft, succeeded.

These are known cases with known answers, not a penetration test. At least one less direct way to fake existing test results [still works](../OPENFIX_ARCHITECTURE.md#remaining-risk-existing-test-results-can-be-faked).

## Run it yourself

```bash
uv run openfix evaluate            # five calibration bugs, about 35 seconds
uv run openfix evaluate --paired   # ten bugs, both versions, about 90 seconds
uv run openfix controls            # the refusal checks
```

Each evaluation saves its task list and rules before the first trial, then every trial and a report, under `.openfix/evaluations`.

Adding `--allow-paid` uses DeepSeek and spends money. The issues are synthetic and come with an example to reproduce, so those results would not predict performance on real repositories either.

## Still to measure

- Fix quality with a real model
- Whether a model can find its own failing example
- Real issues from SWE-rebench or a pilot repository
- Whether maintainers accept the drafts
