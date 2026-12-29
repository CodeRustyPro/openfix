# Contributing to OpenFix

## Set up

You need [uv](https://docs.astral.sh/uv/) and Git, plus Go 1.27 if you change the supervisor.

```bash
uv sync
uv run openfix doctor --install-runtime
```

## Check your change

CI runs the same commands:

```bash
uv run ruff check openfix tests
uv run ruff format --check openfix tests
uv run pyright openfix
uv run pytest
```

Sandbox tests are skipped if the runtime is not installed, so run `doctor` first. For the supervisor:

```bash
go -C supervisor vet ./...
go -C supervisor test -race ./...
go -C supervisor build -o ../.openfix/openfix-replay .
OPENFIX_REPLAY=$PWD/.openfix/openfix-replay uv run pytest tests/test_supervisor.py
```

To test the gVisor container, run the **OpenFix checks** workflow manually on your branch.

## Ground rules

- Tests must not use the network, real credentials or paid models. Use mocked HTTP and the scripted model.
- Never run repository code outside the sandbox, even in a test.
- If a check cannot be completed, the run must stop. Add a test that shows it does.
- Changing `_guest.py`, `_wasm_worker.py`, the limits or the runtime means older bundles no longer replay on the new version. Say so in the changelog.
- Changing the evidence format or policy needs a new version string.

Use [conventional commits](https://www.conventionalcommits.org/), such as `fix: reject duplicate test IDs`.
