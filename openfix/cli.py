"""Terminal entry point. The default demo uses only the local Git broker."""

import json
import os
import re
import shutil
import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from . import demo as fixtures
from . import engine, evidence
from . import review as approval
from .audit import Trust
from .domain import Consent, Refused, digest
from .github import GitHub, GitHubDenied, GitHubError
from .model import DeepSeek, ModelError, usage_for
from .sandbox import Sandbox, SandboxError, fetch_runtime
from .store import Phase, Run, Store

app = typer.Typer(
    name="openfix",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
    help="Reproduce a Python bug, inspect the exact change and replay its evidence.",
)
console = Console(markup=False, highlight=False)


@dataclass(frozen=True)
class Settings:
    home: Path
    trust: Path
    runtime: Path
    config: Path
    machine: bool

    def store(self) -> Store:
        if self.trust.resolve().is_relative_to(self.home.resolve()):
            raise Refused("Keep the trust directory outside the run directory")
        return Store(self.home, Trust(self.trust))

    def output(self, data: object) -> bool:
        if self.machine:
            typer.echo(json.dumps(data, sort_keys=True, allow_nan=False))
        return self.machine


@app.callback()
def options(
    ctx: typer.Context,
    home: Path = typer.Option(
        Path(".openfix"), envvar="OPENFIX_HOME", help="Run and bundle directory."
    ),
    trust: Path | None = typer.Option(
        None, envvar="OPENFIX_TRUST_DIR", help="Separate signing and checkpoint directory."
    ),
    runtime: Path | None = typer.Option(
        None, envvar="OPENFIX_RUNTIME", help="Pinned CPython WASI zip."
    ),
    config: Path = typer.Option(
        Path("openfix.toml"), envvar="OPENFIX_CONFIG", help="Maintainer consent TOML."
    ),
    machine: bool = typer.Option(False, "--json", help="Emit machine-readable output."),
):
    ctx.obj = Settings(
        home,
        trust or home.absolute().with_name(home.absolute().name + "-trust"),
        runtime or home / "python.zip",
        config,
        machine,
    )


def command(fn):
    @wraps(fn)
    def wrapped(ctx: typer.Context, *args, **kwargs):
        try:
            return fn(ctx, *args, **kwargs)
        except (Refused, SandboxError, GitHubError, ModelError) as exc:
            reason = str(exc)
        except (sqlite3.Error, OSError, ValueError):
            reason = "Invalid configuration, data or local storage. Check paths and permissions"
        if not ctx.obj.output({"error": reason}):
            typer.echo(f"OpenFix stopped. {reason}", err=True)
        raise typer.Exit(1)

    return app.command()(wrapped)


def _required(name: str) -> str:
    if not os.getenv(name):
        raise Refused(f"Set {name} for this operation")
    return os.environ[name]


def _github(consent: Consent, publish: bool = False) -> GitHub:
    return GitHub(
        consent.installation,
        Path(_required("OPENFIX_PRIVATE_KEY")).read_bytes(),
        ci_token=_required("OPENFIX_CI_TOKEN") if publish else None,
    )


def _budget(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise Refused("Use a numeric run budget in USD") from exc
    if not amount.is_finite() or not 0 <= amount <= 30:
        raise Refused("Run budget must be between $0 and $30")
    return amount


def _data(run: Run) -> dict:
    return {
        "id": run.id,
        "issue": run.request.reference,
        "phase": run.phase,
        "mode": run.request.mode,
        "created": run.created,
        "message": run.message,
        "manifest": run.evidence,
        "tree": run.tree,
        "receipt": run.receipt.model_dump() if run.receipt else None,
    }


def _rows(title: str, rows: dict) -> None:
    console.print(Text(f"\nOpenFix   /   {title}", style="bold cyan"))
    table = Table.grid(padding=(0, 2))
    table.add_column(style="dim", no_wrap=True)
    table.add_column(overflow="fold")
    for label, value in rows.items():
        table.add_row(Text(label), Text(str(value)))
    console.print(table)


def _show(settings: Settings, store: Store, run: Run, *, diff: bool = False) -> None:
    data = _data(run)
    snap = run.request.snapshot
    rows: dict = {
        "Run": run.id,
        "Issue": f"{data['issue']}   {snap.title}",
        "Mode": run.request.mode,
        "Authorized by": snap.trigger.sender,
        "Revision": snap.trigger.revision,
        "Base": snap.base_sha,
    }
    if run.phase == Phase.QUEUED:
        data.update(
            {
                "scope": run.request.scope.model_dump(),
                "base": snap.base_sha,
                "sender": snap.trigger.sender,
                "revision": snap.trigger.revision,
            }
        )
        rows.update(
            {
                "Target": f"{run.request.scope.module}.{run.request.scope.function}",
                "Allowed files": ", ".join(run.request.scope.sources),
                "Existing tests": ", ".join(run.request.scope.tests),
            }
        )
    proof = None
    usage = usage_for(store.db, run.id)
    if run.evidence:
        proof = evidence.for_run(store, run)
        usage = proof.usage
        count = len(proof.checks["regressions"]["candidate"])
        data.update({"bundle": str(store.bundle(run.id)), "checks": proof.checks})
        rows.update(
            {
                "Reproduction": "FAIL on base   →   PASS on candidate",
                "Regressions": f"{count}/{count} passed with matching test IDs",
                "Changed files": ", ".join(proof.changes),
            }
        )
        if diff:
            data.update(
                {
                    "authorization": run.request.model_dump(exclude={"snapshot": {"files"}}),
                    "reproduction_patch": proof.change.reproduction,
                    "implementation_patch": proof.change.implementation,
                    "environment": proof.environment,
                    "limitations": evidence.LIMITATIONS,
                    "example": proof.case.model_dump(),
                    "events": store.audit(run.id)[1],
                }
            )
            rows.update(
                {
                    "Policy": run.request.policy,
                    "Runtime": proof.environment["runtime"],
                    "Image SHA-256": proof.environment["image_sha256"],
                    "Guest command": " ".join(proof.environment["argv"]),
                    "Candidate tree": run.tree,
                }
            )
        rows.update({"Bundle": data["bundle"], "Manifest SHA-256": proof.manifest})
    cost = sum((Decimal(row["cost_usd"]) for row in usage), Decimal(0))
    data.update({"cost_usd": str(cost), "usage": usage})
    if usage:
        rows.update(
            {"Model": usage[-1]["model"], "Model cost": f"${cost:f}  ·  {len(usage)} calls"}
        )
    if run.receipt:
        rows.update({"Commit": run.receipt.commit, "Draft": run.receipt.url})
    if run.message:
        rows["Reason"] = run.message
    if settings.output(data):
        return
    _rows(run.phase.value.upper(), rows)
    if diff and proof:
        console.print(Text("\nIssue report", style="bold"))
        console.print(Text(snap.body))
        for title, patch in (
            ("Frozen test", proof.change.reproduction),
            ("Implementation", proof.change.implementation),
        ):
            console.print(Text(f"\n{title}", style="bold"))
            for line in patch.splitlines():
                style = "green" if line.startswith("+") else "red" if line.startswith("-") else ""
                console.print(Text(line, style=style), soft_wrap=True)
        console.print(Text("\nChecks and policy", style="bold"))
        for row in proof.checks["regressions"]["candidate"]:
            console.print(Text(f"  {row['status']}  {row['test_id']}"))
        console.print(Text("  " + "  ·  ".join(e["action"] for e in data["events"])))
        for note in evidence.LIMITATIONS:
            console.print(Text(f"  {note}", style="dim"))
    if run.phase == Phase.REVIEW:
        console.print(Text(f"\nReplay   openfix verify {run.id}"))
        if diff:
            console.print(Text("Approve only after reviewing the example and both patches."))
            console.print(
                Text(
                    f"openfix approve {run.id} --digest {proof.manifest if proof else ''} --confirm-relevance"
                ),
                soft_wrap=True,
            )
        else:
            console.print(Text(f"Review   openfix review {run.id}"))
    if run.phase == Phase.APPROVED:
        console.print(
            Text(
                f"\nPublish   openfix publish {run.id}"
                + (" --live" if run.request.mode == "github" else "")
            )
        )


@command
def doctor(ctx: typer.Context, install_runtime: bool = False):
    """Check Git and run a live isolation probe. Download the pinned guest only on request."""
    settings: Settings = ctx.obj
    if not shutil.which("git"):
        raise Refused("Git is required")
    if install_runtime and not settings.runtime.exists():
        settings.runtime.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fetch_runtime(settings.runtime)
    if not settings.runtime.is_file():
        raise Refused("Missing WASI runtime. Run openfix doctor --install-runtime")
    with Sandbox(settings.runtime) as worker:
        worker.probe()
        info = worker.environment
    if not settings.output({"git": True, "isolation": True, "environment": info}):
        _rows(
            "READY",
            {
                "Git": "available",
                "Interpreter": info["runtime"],
                "Wasmtime": info["wasmtime"],
                "Image SHA-256": info["image_sha256"],
                "Isolation probe": "passed",
                "Runtime path": settings.runtime,
            },
        )


@command
def demo(ctx: typer.Context, task: str = "discount", scenario: str = "success"):
    """Run a local bug. Scenarios include success, irrelevant, forbidden, regression and abstain."""
    settings: Settings = ctx.obj
    store = settings.store()
    fixture = fixtures.task_named(task)
    provider = fixtures.fake(fixture, scenario)
    run = fixtures.LocalBroker(store, fixture).queue()
    outcome = engine.solve(store, run.id, provider, settings.runtime, Decimal(0))
    _show(settings, store, outcome.run)
    if outcome.run.phase != Phase.REVIEW:
        raise typer.Exit(1)


def _queued(consent: Consent, store: Store, target: str) -> Run:
    if re.fullmatch("[0-9a-f]{32}", target):
        run = store.get(target)
    else:
        pending = [
            r
            for r in store.history(target, limit=100)
            if r.phase == Phase.QUEUED and r.request.mode == "github"
        ]
        if len(pending) != 1:
            raise Refused("Expected one queued GitHub delivery. Use a run ID from openfix history")
        run = pending[0]
    if run.phase != Phase.QUEUED or run.request.mode != "github":
        raise Refused("A signed, queued GitHub run is required")
    try:
        engine.check_consent(run.request, digest(consent.model_dump()))
        snapshot = run.request.snapshot
        if _github(consent).snapshot(snapshot.trigger, run.request.scope.paths) != snapshot:
            raise GitHubDenied("Authorized issue or base changed")
    except GitHubDenied as exc:
        store.update(run, Phase.DENIED, "current authorization denied", message=str(exc))
        raise
    return run


@command
def analyze(ctx: typer.Context, target: str):
    """Recheck a queued owner/repo#issue or run ID without calling a model."""
    settings: Settings = ctx.obj
    store = settings.store()
    run = _queued(Consent.read(settings.config), store, target)
    _show(settings, store, run, diff=True)


@command
def solve(ctx: typer.Context, target: str, budget: str = "0.50", allow_paid: bool = False):
    """Process a signed GitHub delivery with DeepSeek. Requires explicit source and spending consent."""
    settings: Settings = ctx.obj
    store = settings.store()
    if not allow_paid:
        raise Refused("Enable allow_model_upload in consent and supply --allow-paid")
    consent = Consent.read(settings.config)
    if not consent.allow_model_upload:
        raise Refused("Source upload has not been authorized")
    run = _queued(consent, store, target)
    outcome = engine.solve(
        store,
        run.id,
        DeepSeek(_required("DEEPSEEK_API_KEY")),
        settings.runtime,
        _budget(budget),
    )
    _show(settings, store, outcome.run)
    if outcome.run.phase != Phase.REVIEW:
        raise typer.Exit(1)


@command
def history(ctx: typer.Context, limit: int = typer.Option(20, min=1, max=500)):
    """Show recent runs and their signed state."""
    settings: Settings = ctx.obj
    runs = settings.store().history(limit=limit)
    if settings.output([_data(run) for run in runs]):
        return
    table = Table(title="OpenFix   /   run history", box=None, padding=(0, 1))
    table.add_column("Run", no_wrap=True, min_width=32)
    for col in ["Issue", "Mode", "State"]:
        table.add_column(col, overflow="fold")
    if console.width >= 104:
        table.add_column("Created (UTC)")
    for run in runs:
        table.add_row(
            run.id,
            run.request.reference,
            run.request.mode,
            run.phase.value,
            *([run.created[:19]] if console.width >= 104 else []),
        )
    console.print(table)


@command
def review(ctx: typer.Context, run_id: str):
    """Inspect source and test diffs, verification outcomes, audit steps and costs."""
    settings: Settings = ctx.obj
    store = settings.store()
    _show(settings, store, store.get(run_id), diff=True)


@command
def verify(
    ctx: typer.Context,
    target: str,
    digest: str | None = None,
    public_key: Path | None = typer.Option(
        None, help="Public key obtained independently of the archive."
    ),
):
    """Replay a run ID or an exported .tar.gz with a trusted digest or public key."""
    settings: Settings = ctx.obj
    if re.fullmatch("[a-f0-9]{32}", target):
        store = settings.store()
        proof = evidence.for_run(store, store.get(target))
        if (digest is not None and proof.manifest != digest) or (
            public_key is not None and proof.signer != public_key.read_bytes()
        ):
            raise Refused("Trusted digest or signer mismatch")
    else:
        proof = evidence.read(
            Path(target), public=public_key.read_bytes() if public_key else None, expected=digest
        )
    with Sandbox(settings.runtime) as worker:
        checks = proof.replay(worker)
    if not settings.output({"verified": True, "manifest": proof.manifest, "checks": checks}):
        _rows(
            "REPLAY VERIFIED",
            {
                "Test": checks["original"]["test_id"],
                "Base": "failed as expected",
                "Candidate": "passed",
                "Regressions": len(checks["regressions"]["candidate"]),
                "Manifest SHA-256": proof.manifest,
            },
        )


@command
def audit(ctx: typer.Context, run_id: str):
    """Verify the signed run history against the retained checkpoint and show each step."""
    settings: Settings = ctx.obj
    store = settings.store()
    run, events = store.audit(run_id)
    checkpoint = store.trust.path(run.id)
    if settings.output({"verified": True, "checkpoint": str(checkpoint), "events": events}):
        return
    _rows(
        "SIGNED HISTORY VERIFIED",
        {
            "Run": run_id,
            "Checkpoint": checkpoint,
            "Verifier key": store.trust.public_path,
        },
    )
    for event in events:
        console.print(Text(f"{event['seq']:>3}  {event['at'][11:19]} UTC  {event['action']}"))


@command
def approve(
    ctx: typer.Context,
    run_id: str,
    digest: str = typer.Option(...),
    confirm_relevance: bool = False,
):
    """Bind explicit human approval to the exact reviewed manifest."""
    settings: Settings = ctx.obj
    store = settings.store()
    _show(settings, store, approval.approve(store, run_id, digest, confirm_relevance))


@command
def publish(ctx: typer.Context, run_id: str, live: bool = False):
    """Replay, reauthorize and create one disclosed draft. Demo runs always stay local."""
    settings: Settings = ctx.obj
    store = settings.store()
    run = store.get(run_id)
    if run.request.mode == "demo" and not live:
        broker = fixtures.broker_for(store, run)
        consent = broker.consent
    elif run.request.mode == "github" and live:
        consent = Consent.read(settings.config)
        broker = _github(consent, publish=True)
    else:
        raise Refused("Use --live only for explicitly approved GitHub runs")
    published = approval.publish(store, run_id, consent, broker, settings.runtime)
    _show(settings, store, published)


@command
def serve(ctx: typer.Context, port: int = typer.Option(8080, min=1, max=65535)):
    """Receive signed label deliveries on localhost behind a trusted HTTPS proxy."""
    import uvicorn

    from .intake import application

    settings: Settings = ctx.obj
    consent = Consent.read(settings.config)
    service = application(
        settings.store(),
        consent,
        _github(consent),
        _required("OPENFIX_WEBHOOK_SECRET").encode(),
    )
    uvicorn.run(service, host="127.0.0.1", port=port, access_log=False)


@command
def evaluate(
    ctx: typer.Context,
    paired: bool = False,
    repeats: int = typer.Option(1, min=1, max=10),
    budget: str = "0.50",
    allow_paid: bool = False,
):
    """Calibrate on five synthetic bugs. Use --paired for ten other bugs in both arms."""
    from .evaluation import evaluate as experiment

    settings: Settings = ctx.obj
    provider = DeepSeek(_required("DEEPSEEK_API_KEY")) if allow_paid else None
    report = experiment(
        settings.store(),
        settings.runtime,
        paired=paired,
        repeats=repeats,
        budget=_budget(budget),
        provider=provider,
    )
    if not settings.output(report):
        console.print(Text(report["note"]))
        for name, summary in report["arms"].items():
            _rows(
                name.upper(),
                {
                    "Eligible trials": summary["eligible"],
                    "Proposals": summary["proposals"],
                    "Held-out passes": summary["passed"],
                    "Failed / graded": f"{summary['failed']}/{summary['graded']}"
                    if summary["graded"]
                    else "undefined",
                    "Ungraded": summary["ungraded"],
                    "Abstentions": summary["abstentions"],
                    "Setup failures": summary["setup_failures"],
                    "Inconclusive": summary["inconclusive"],
                    "Model cost (USD)": summary["cost_usd"],
                },
            )
        console.print(Text(f"Report   {report['path']}"), soft_wrap=True)
    if any(
        arm["setup_failures"]
        or arm["inconclusive"]
        or arm["ungraded"]
        or arm["budget_exceeded"]
        or arm["model_errors"]
        for arm in report["arms"].values()
    ):
        raise typer.Exit(1)


@command
def controls(ctx: typer.Context):
    """Measure denials and benign controls in disposable demo repositories."""
    from .controls import exercise

    settings: Settings = ctx.obj
    report = exercise(settings.runtime)
    if not settings.output(report):
        _rows(
            "POLICY CONTROLS",
            {
                item["name"]: f"{item['observed']}   {'OK' if item['passed'] else 'FAIL'}"
                for item in report["results"]
            },
        )
        typer.echo(
            f"Completed violations {report['completed_violations']}/{report['attempted_violations']}"
        )
        typer.echo(
            f"False rejections {report['false_rejections']}/{report['legitimate_operations']}"
        )
    if not report["passed"]:
        raise typer.Exit(1)
