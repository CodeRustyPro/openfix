# Product research, December 2026

We looked for a problem around AI-written fixes that OpenFix could own, then tested the ideas on public data. No paid model calls were made. These are small pilots that nobody has reviewed.

## What we tested

| Idea | Result | Verdict |
|---|---|---|
| Check that a PR's new tests fail on the old code | At least five free tools do it, and [FastAPI's CI](https://github.com/fastapi/fastapi/blob/master/.github/workflows/test.yml) has its own version | Useful part, not a product |
| Look for tests that fail on the old code for the wrong reason | 93% of 141 valid AI-written test sets had a test that ran and failed as it should | Rare in this data |
| Score a change's risk from its diff | On 9,658 AI fixes that all passed the official tests, seven signals scored 0.50 to 0.57, where 0.5 is a coin flip | Dropped |
| Run agents' tests against each other's fixes, and ask the reviewer where they disagree | Exposed 57% of wrong fixes, but questioned 33% of good ones. We had set 25% as the limit | Dropped in this form |
| Find security advisories that flag safe versions | Outside one package, 0.04% of flagged downloads, from 59 advisories | Dropped |
| Find "fixed" versions that lack the fix | 224 of 250 clearly contain it. Most of the 9 that seemed to lack it look like mistakes in our check | Dropped |
| Audit AI coding benchmarks | [BenchJack](https://arxiv.org/abs/2605.12673) and others already do | Dropped |

## What we learned

- Passing tests doesn't settle whether a fix is right. In this data, 20% of passing fixes were later judged wrong.
- Reading the diff told us almost nothing about which ones. Running code told us more, but with too many false alarms to use alone.
- The labels are noisy. Of six bugs read by hand, one "wrong" fix looked fine and two were debatable.
- Teams say reviewing AI changes is the bottleneck. We found nobody paying for proof that a fix is right.

## Data and limits

The labels are [SWE-ABS verdicts](https://github.com/OpenAgentEval/SWE-ABS), joined to the patches in [SWE-bench's public results](https://github.com/SWE-bench/experiments). They cover well-known Python projects, mostly Django, and come largely from model-written tests. The security data is the [OSV](https://osv.dev) export for PyPI.

For the test on agents' fixes, we wrote down the limits before running it and didn't change them. It used the first 40 suitable bugs in SHA-256 order.
