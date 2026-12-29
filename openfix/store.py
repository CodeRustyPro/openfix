"""One conditional state transition and one redacted audit entry per transaction."""

import fcntl
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum, auto
from pathlib import Path
from uuid import uuid4

from .audit import Trust, check_chain
from .domain import Record, Refused, Request, digest, encode
from .github import Receipt
from .model import Reproduction


class Phase(StrEnum):
    QUEUED = auto()
    BASELINE = auto()
    REPRODUCING = auto()
    REPAIRING = auto()
    VERIFYING = auto()
    REVIEW = auto()
    APPROVED = auto()
    PUBLISHING = auto()
    PUBLISHED = auto()
    DENIED = auto()
    INCONCLUSIVE = auto()
    ABSTAINED = auto()
    PROPOSED = auto()
    GRADED = auto()


_ALLOWED = {
    Phase.QUEUED: {Phase.BASELINE},
    Phase.BASELINE: {Phase.REPRODUCING, Phase.REPAIRING},
    Phase.REPRODUCING: {Phase.REPAIRING},
    Phase.REPAIRING: {Phase.VERIFYING},
    Phase.VERIFYING: {Phase.REPAIRING, Phase.REVIEW, Phase.PROPOSED},
    Phase.PROPOSED: {Phase.GRADED},
    Phase.REVIEW: {Phase.APPROVED},
    Phase.APPROVED: {Phase.PUBLISHING},
    Phase.PUBLISHING: {Phase.PUBLISHED},
}
_WORKING = {Phase.QUEUED, Phase.BASELINE, Phase.REPRODUCING, Phase.REPAIRING, Phase.VERIFYING}


class Run(Record):
    id: str
    request: Request
    created: str
    phase: Phase = Phase.QUEUED
    message: str = ""
    frozen: Reproduction | None = None
    evidence: str | None = None
    archive_sha256: str | None = None
    tree: str | None = None
    approval: str | None = None
    receipt: Receipt | None = None
    version: int = 0

    def binding(self) -> str:
        if not self.evidence or not self.tree or self.request.mode == "evaluation":
            raise Refused("Run has no publishable evidence")
        return digest(
            {
                "run": self.id,
                "authorization": self.request.model_dump(),
                "tree": self.tree,
                "manifest": self.evidence,
                "archive_sha256": self.archive_sha256,
                "relevance_confirmed": True,
            }
        )


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


class Store:
    def __init__(self, home: Path, trust: Trust):
        self.home, self.trust = home, trust
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = home / "runs.sqlite"
        with self.connection() as db:
            db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, reference TEXT NOT NULL, data BLOB NOT NULL,
                    delivery TEXT UNIQUE, payload TEXT UNIQUE
                );
                CREATE TABLE IF NOT EXISTS events (
                    run TEXT NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL, data BLOB NOT NULL,
                    PRIMARY KEY(run, seq)
                );
                CREATE TABLE IF NOT EXISTS ingress (
                    received TEXT, reason TEXT, payload_sha256 TEXT
                );
            """)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.db, timeout=15)
        try:
            with db:
                yield db
        finally:
            db.close()

    def bundle(self, run_id: str) -> Path:
        self.trust.path(run_id)
        return self.home / f"{run_id}.tar.gz"

    @contextmanager
    def exclusive(self, run_id: str) -> Iterator[None]:
        # The OS releases this on a crash. A retry can then reconcile a partial publication.
        with self.bundle(run_id).with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Refused("This run is already active") from exc
            yield

    def ingress_denial(self, reason: str, payload: str) -> None:
        with self.connection() as db:
            db.execute("INSERT INTO ingress VALUES(?,?,?)", (now(), reason, payload))

    def lookup(self, delivery: str, payload: str) -> str | None:
        with self.connection() as db:
            return self._duplicate(db, delivery, payload)

    @staticmethod
    def _duplicate(db: sqlite3.Connection, delivery: str, payload: str) -> str | None:
        rows = db.execute(
            "SELECT id,payload FROM runs WHERE delivery=? OR payload=?", (delivery, payload)
        ).fetchall()
        if not rows:
            return None
        if len(rows) != 1 or rows[0][1] != payload:
            raise Refused("Delivery ID was reused for different content")
        return rows[0][0]

    def create(
        self, request: Request, *, delivery: str | None = None, payload: str | None = None
    ) -> Run:
        if request.mode == "github" and (not delivery or not payload):
            raise Refused("GitHub runs need a signed delivery")
        run = Run(id=uuid4().hex, request=request, created=now())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if delivery and payload:
                found = self._duplicate(db, delivery, payload)
                if found:
                    return self._read(db, found)[0]
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?,?)",
                (run.id, request.reference, b"", delivery, payload),
            )
            return self._record(
                db,
                run,
                [],
                "authorized",
                {
                    "request": digest(request.model_dump()),
                    "payload": payload,
                    "policy": request.policy,
                    "mode": request.mode,
                },
            )

    def _record(
        self, db: sqlite3.Connection, run: Run, events: list[dict], action: str, facts: dict
    ) -> Run:
        version = len(events) + 1
        run = run.model_copy(update={"version": version})
        event = {
            "run": run.id,
            "seq": version,
            "at": now(),
            "phase": run.phase.value,
            "action": action,
            "facts": facts,
            "state": digest(run.model_dump()),
            "previous": digest(events[-1]) if events else "0" * 64,
        }
        db.execute("UPDATE runs SET data=? WHERE id=?", (encode(run.model_dump()), run.id))
        db.execute("INSERT INTO events VALUES(?,?,?)", (run.id, version, encode(event)))
        self.trust.anchor(run.id, {"run": run.id, "seq": version, "head": digest(event)})
        return run

    def _read(self, db: sqlite3.Connection, run_id: str) -> tuple[Run, list[dict]]:
        row = db.execute("SELECT data FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise Refused("Unknown run ID")
        try:
            run = Run.model_validate_json(row[0])
            events = [
                json.loads(r[0])
                for r in db.execute("SELECT data FROM events WHERE run=? ORDER BY seq", (run_id,))
            ]
            head = check_chain(events, run_id)
            self.trust.verify(run_id, {"run": run_id, "seq": len(events), "head": head})
            if (
                run.id != run_id
                or run.version != len(events)
                or events[-1]["state"] != digest(run.model_dump())
            ):
                raise Refused("Run changed since its signed checkpoint")
            return run, events
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise Refused("Run data or audit history is invalid") from exc

    def audit(self, run_id: str) -> tuple[Run, list[dict]]:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._read(db, run_id)

    def get(self, run_id: str) -> Run:
        return self.audit(run_id)[0]

    def history(self, reference: str | None = None, limit: int = 30) -> list[Run]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT id FROM runs WHERE (? IS NULL OR reference=?) ORDER BY rowid DESC LIMIT ?",
                (reference, reference, limit),
            ).fetchall()
        return [self.get(row[0]) for row in rows]

    def update(
        self,
        run: Run,
        phase: Phase,
        action: str,
        *,
        facts: dict | None = None,
        message: str = "",
        **changes: object,
    ) -> Run:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current, events = self._read(db, run.id)
            if current != run:
                raise Refused("Run changed. Review the current state first")
            same = phase == run.phase and phase in {Phase.VERIFYING, Phase.REVIEW, Phase.PUBLISHING}
            stopped = phase == Phase.DENIED and run.phase in _ALLOWED
            failed = run.phase in _WORKING and phase in {Phase.INCONCLUSIVE, Phase.ABSTAINED}
            if not (same or stopped or failed or phase in _ALLOWED.get(run.phase, set())):
                raise Refused(f"Cannot move from {run.phase} to {phase}")
            allowed_changes = {
                (Phase.REPRODUCING, Phase.REPAIRING): {"frozen"},
                (Phase.VERIFYING, Phase.REVIEW): {"evidence", "archive_sha256", "tree"},
                (Phase.REVIEW, Phase.APPROVED): {"approval"},
                (Phase.PUBLISHING, Phase.PUBLISHED): {"receipt"},
            }
            if set(changes) != allowed_changes.get((run.phase, phase), set()):
                raise Refused("State transition has missing or unauthorized fields")
            if (
                run.phase == Phase.BASELINE
                and phase == Phase.REPAIRING
                and run.request.condition != "baseline"
            ):
                raise Refused("This repair requires a frozen failing example")
            if phase == Phase.DENIED:
                changes["approval"] = None
            if phase == Phase.REVIEW and (run.request.mode == "evaluation" or not run.frozen):
                raise Refused("Review requires a verified non-evaluation run")
            if phase == Phase.PROPOSED and run.request.mode != "evaluation":
                raise Refused("Only offline trials enter grading")
            if phase == Phase.APPROVED and changes.get("approval") != run.binding():
                raise Refused("Approval does not cover the evidence")
            if phase in {Phase.PUBLISHING, Phase.PUBLISHED} and run.approval != run.binding():
                raise Refused("Approval no longer matches the run")
            if phase == Phase.PUBLISHED and not isinstance(changes.get("receipt"), Receipt):
                raise Refused("Publication requires a verified receipt")
            new = run.model_copy(update={"phase": phase, "message": message, **changes})
            return self._record(db, new, events, action, facts or {})
