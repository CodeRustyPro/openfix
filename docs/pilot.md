# Connect a pilot repository

Use a small repository you own, with GitHub Actions disabled. The GitHub and DeepSeek adapters have only been tested against mocked HTTP, so treat your first live run as a test of OpenFix itself.

## 1. Prepare the repository

OpenFix refuses a repository it cannot fully account for. Check that:

- Actions are disabled under **Settings → Actions → General**. A draft pull request could otherwise start a workflow before you review it.
- Every file is a regular, non-executable file. Symlinks, submodules and executable files are refused. The limit is 1,024 files and folders.
- Tests are `unittest` modules named `tests/test_*.py`. Leave out `tests/__init__.py`, which the scope rules do not accept.
- The code needs only the standard library. Each Python file is at most 128 KiB, and all of them together at most 700,000 bytes.

## 2. Create the GitHub App

Create a private App with these repository permissions, subscribe it to the **Issues** event, and install it on the pilot repository only.

| Permission | Access | Used for |
|---|---|---|
| Metadata | Read | Checking that whoever added the label can write |
| Issues | Read | Rechecking the issue and its label |
| Contents | Read and write | Reading source, then creating one `openfix/RUN_ID` branch |
| Pull requests | Read and write | Creating one draft |

OpenFix requests a read-only token for intake. It requests a write token only while publishing.

Set the webhook URL to `https://YOUR_HOST/webhooks/github` and generate a secret with `openssl rand -hex 32`.

You also need a fine-grained personal access token for the pilot repository with **Administration: Read**. OpenFix uses it only to confirm that Actions are still disabled before it publishes. Keeping it separate means the App never needs administration access.

## 3. Write the consent file

Copy [`examples/openfix.toml`](../examples/openfix.toml) to `openfix.toml`.

| Value | Where to find it |
|---|---|
| `app_id` | The App's settings page |
| `installation_id` | The number at the end of the installation's settings URL |
| `repo_id` | `gh api repos/OWNER/REPO --jq .id` |

List each issue with the function that may change. `sources` and `tests` together must name every `.py` file in the repository. Leave both `allow_` settings off until you want that step to work.

## 4. Provide credentials

| Variable | Contents | Needed by |
|---|---|---|
| `OPENFIX_PRIVATE_KEY` | Path to the App's private key file | `serve`, `analyze`, `solve`, `publish` |
| `OPENFIX_WEBHOOK_SECRET` | The webhook secret, at least 32 bytes | `serve` |
| `DEEPSEEK_API_KEY` | DeepSeek key | `solve` |
| `OPENFIX_CI_TOKEN` | The Administration: Read token | `publish` |

Set each one only in the terminal that needs it. Keep them out of the pilot repository.

## 5. Run one issue

Start the receiver behind an HTTPS proxy. It listens on localhost and only queues work.

```bash
uv run openfix serve --port 8080
```

Add the `openfix:fix` label to a listed issue. Then, in another terminal:

```bash
uv run openfix analyze OWNER/REPO#42                # recheck the authorization and scope
uv run openfix solve OWNER/REPO#42 --allow-paid     # sends the listed sources to DeepSeek
uv run openfix review RUN_ID
uv run openfix approve RUN_ID --digest MANIFEST --confirm-relevance
uv run openfix publish RUN_ID --live
```

`solve` needs `allow_model_upload = true`, and `publish` needs `allow_draft = true`. Set both before you add the label, because a run queued under different consent is refused.

## Costs

Before each call, OpenFix reserves the most that call could cost at peak prices, about $0.32. It then replaces the reservation with the reported usage. A `--budget` below $0.32 therefore stops before the first call. The default is $0.50 per run.

Each run directory also has hard limits of $5 for calibration, $25 for pilot runs and paired evaluation, and $30 overall. A call with an unknown outcome keeps its full reservation. Prices were checked on December 28, 2026.

## When something stops

| What you see | What to do |
|---|---|
| Labeling does nothing, and the App's **Recent Deliveries** page shows a 403 | The signature, sender, issue or file list did not match. Check that the consent file lists the issue and every `.py` file, then restart `serve` and label the issue again. |
| Issue or label changed | Any edit or comment updates the issue's revision. Remove the label and add it again. |
| Approval withdrawn | The evidence, consent, issue or base branch changed. Label the issue again to start a new run. |
| `publish` failed partway | Run the same command again. It finds the existing branch or draft instead of creating another. |
| The process died during `solve` | That run cannot resume. Label the issue again. |

## Protect the records

Runs and bundles go in `.openfix`. The signing key and signed checkpoints go in `.openfix-trust`. Back up the trust directory somewhere else. Someone who can rewrite both directories can rewrite the history.

Bundles contain the source you selected, so share them only with people who may read it.
