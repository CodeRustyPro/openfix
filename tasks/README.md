# The five pilot tasks

Fixed on 2026-12-28, before any model call. No swaps after this.

## Rule

1. Take the Python tasks from the newest SWE-rebench split with prebuilt images. That is [`ibragim-badertdinov/swe-rebench-11-2026`](https://hub.harborframework.com/orgs/ibragim-badertdinov/datasets/swe-rebench-11-2026) 1.0.0 on Harbor Hub, content hash `58c2bb6710562a4119e047595137af7a6014039987820d204dcfb3cf734e0021`. It has 100 tasks, 16 of them Python, from pull requests opened July to October 2026.
2. Sort them by the SHA-256 of the task ID.
3. Take the first five from different repositories whose image fits the runner and whose known fix passes in gVisor.

## Chosen

| Order | Task | SHA-256 | Image (compressed) | Target / other tests | Check |
|---|---|---|---|---|---|
| 1 | `music-assistant__server-6213` | `0d90f885c7` | 1078 MB | 2 / 0 | [Passed](https://github.com/CodeRustyPro/openfix/actions/runs/52473631368) |
| 2 | `destiny-evidence__data-extraction-evaluation-toolkit-449` | `1a9142d1f1` | 3728 MB | 2 / 31 | [Passed](https://github.com/CodeRustyPro/openfix/actions/runs/52473640194) |
| 3 | `docling-project__docling-4438` | `483cc801d9` | 4629 MB | 1 / 33 | [Passed](https://github.com/CodeRustyPro/openfix/actions/runs/52473647414) |
| 4 | `bytedance__deer-flow-6297` | `4d56f14497` | 691 MB | 14 / 17 | [Passed](https://github.com/CodeRustyPro/openfix/actions/runs/52473656578) |
| 5 | `r-uben__socr-243` | `609abfd25f` | 535 MB | 6 / 3 | [Passed](https://github.com/CodeRustyPro/openfix/actions/runs/52473665406) |

## Left out

None of the first five was skipped, so every task below lost its place to the order alone.

| Order | Task | SHA-256 | Why |
|---|---|---|---|
| 6 | `mrveiss__autobot-ai-19269` | `630334b52c` | Not needed. Its known fix also [passed](https://github.com/CodeRustyPro/openfix/actions/runs/52473674042) |
| 7 | `the-momentum__open-wearables-1751` | `672a872048` | Can't run: its tests start Postgres as another user, which needs root ([failed](https://github.com/CodeRustyPro/openfix/actions/runs/52472782239)) |
| 8 | `roian6__apple-health-ai-bridge-111` | `7465ffa33a` | Not needed. Its known fix also [passed](https://github.com/CodeRustyPro/openfix/actions/runs/52473682513) |
| 9 | `sciunto-org__python-bibtexparser-620` | `99230be48d` | Not needed. Its known fix also [passed](https://github.com/CodeRustyPro/openfix/actions/runs/52472798289) |
| 10 | `langgenius__dify-official-plugins-3918` | `a356f30f1b` | Not needed. Its known fix also [passed](https://github.com/CodeRustyPro/openfix/actions/runs/52473690921) |
| 11 | `uriyyo__fastapi-pagination-2067` | `bb40e1f21d` | Not needed, not run |
| 12 | `hidiho01__home-assistant-frank_energie-227` | `cbd5a7561b` | Not needed, not run |
| 13 | `hydra-ecosystem__omegaconf-1344` | `f956656184` | Not needed, not run |
| 14 | `bee-san__pywhat-275` | `fa28b1767b` | Not needed, not run |
| 15 | `music-assistant__server-6675` | `fab9bd4666` | Not needed, not run. Same repository as number 1 |
| 16 | `sam-dumont__immich-memories-2810` | `fd676961e2` | Not needed, not run |

`holoviz__param-1117` is the debugging task. It was picked by hand and never counts towards the score.

## Read results with this in mind

- Tasks 3, 8 and 10 [failed](https://github.com/CodeRustyPro/openfix/actions/runs/52472749965) at first because our container gave `uv` no cache it could write to. We fixed that for every task and reran numbers 1–6, 8 and 10. Without the fix, the rule would have picked task 6 in place of task 3.
- Five tasks can show whether the loop works. They can't measure a success rate.
- The issue text is the benchmark's `instruction.md`. It can include requirements the original issue didn't, which makes a task easier than the real issue.
- These fixes are public, so a model may have seen them in training.
