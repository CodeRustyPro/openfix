"""SQLite holds the maximum cost until the provider reports validated usage."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal, localcontext
from pathlib import Path

NANOS = 1_000_000_000
CAPS = {"calibration": 5 * NANOS, "pilot": 25 * NANOS}
TOTAL_CAP = 30 * NANOS


class ModelError(Exception):
    pass


class BudgetExceeded(ModelError):
    pass


@dataclass(frozen=True)
class Quote:
    provider: str
    model: str
    max_input_tokens: int
    max_output_tokens: int
    reserved_nanos: int


@dataclass(frozen=True)
class Usage:
    model: str
    system_fingerprint: str | None
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    cost_nanos: int


@contextmanager
def _connection(db: Path) -> Iterator[sqlite3.Connection]:
    try:
        with closing(sqlite3.connect(db, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError as exc:
                # A competing opener can hold the journal lock before busy_timeout applies.
                # BEGIN IMMEDIATE serializes reservations in either journal mode.
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
            conn.execute("""
                CREATE TABLE IF NOT EXISTS model_calls (
                    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, bucket TEXT NOT NULL,
                    run_cap INTEGER NOT NULL, phase TEXT NOT NULL, timestamp TEXT NOT NULL,
                    provider TEXT NOT NULL, model TEXT NOT NULL, system_fingerprint TEXT,
                    max_input_tokens INTEGER NOT NULL, max_output_tokens INTEGER NOT NULL,
                    prompt_tokens INTEGER, cached_tokens INTEGER, completion_tokens INTEGER,
                    reserved_nanos INTEGER NOT NULL, cost_nanos INTEGER NOT NULL,
                    status TEXT NOT NULL, CHECK (cost_nanos BETWEEN 0 AND reserved_nanos)
                )
            """)
            yield conn
    except sqlite3.Error:
        raise ModelError("Could not access the model budget ledger") from None


def usage_for(db: Path, run_id: str) -> list[dict]:
    with _connection(db) as conn, localcontext(prec=12):
        result = []
        for row in conn.execute("SELECT * FROM model_calls WHERE run_id=? ORDER BY id", (run_id,)):
            entry = dict(row)
            for field in ("reserved", "cost"):
                entry[f"{field}_usd"] = format(Decimal(entry.pop(f"{field}_nanos")) / NANOS, "f")
            del entry["run_cap"]
            result.append(entry)
        return result


class Ledger:
    def __init__(self, db: Path, run_id: str, budget_usd: Decimal, bucket: str):
        self.db = db
        self.run_id = run_id
        self.bucket = "pilot" if bucket == "evaluation" else bucket
        if not run_id or self.bucket not in CAPS:
            raise ModelError("Invalid model run or budget bucket")
        if not budget_usd.is_finite() or budget_usd < 0:
            raise ModelError("Invalid model budget")
        with localcontext(prec=12, rounding=ROUND_DOWN):
            self.cap = int(min(budget_usd, Decimal(30)) * NANOS)

    def reserve(self, phase: str, quote: Quote) -> int:
        with _connection(self.db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            totals = conn.execute(
                """
                SELECT COALESCE(SUM(cost_nanos), 0) AS total,
                       COALESCE(SUM(cost_nanos) FILTER (WHERE bucket=?), 0) AS pool,
                       COALESCE(SUM(cost_nanos) FILTER (WHERE run_id=?), 0) AS spent,
                       MIN(run_cap) FILTER (WHERE run_id=?) AS cap,
                       MIN(bucket) FILTER (WHERE run_id=?) AS bucket
                FROM model_calls
            """,
                (self.bucket, self.run_id, self.run_id, self.run_id),
            ).fetchone()
            if totals["bucket"] is not None and totals["bucket"] != self.bucket:
                raise ModelError("Cannot change the budget bucket for an existing run")
            cap = self.cap if totals["cap"] is None else min(self.cap, totals["cap"])
            remaining = min(
                TOTAL_CAP - totals["total"],
                CAPS[self.bucket] - totals["pool"],
                cap - totals["spent"],
            )
            denied = quote.reserved_nanos > remaining
            amount = 0 if denied else quote.reserved_nanos
            cursor = conn.execute(
                """
                INSERT INTO model_calls (
                    run_id, bucket, run_cap, phase, timestamp, provider, model,
                    max_input_tokens, max_output_tokens, reserved_nanos, cost_nanos, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    self.run_id,
                    self.bucket,
                    cap,
                    phase,
                    datetime.now(UTC).isoformat(),
                    quote.provider,
                    quote.model,
                    quote.max_input_tokens,
                    quote.max_output_tokens,
                    amount,
                    amount,
                    "budget_exceeded" if denied else "reserved",
                ),
            )
            call_id = cursor.lastrowid
        if denied:
            raise BudgetExceeded("Model budget cannot cover another call")
        assert call_id is not None
        return call_id

    def finish(self, call_id: int, status: str, usage: Usage | None) -> None:
        with _connection(self.db) as conn:
            if usage is None:
                conn.execute("UPDATE model_calls SET status='uncertain' WHERE id=?", (call_id,))
                return
            conn.execute(
                """
                UPDATE model_calls SET status=?, model=?, system_fingerprint=?,
                    prompt_tokens=?, cached_tokens=?, completion_tokens=?, cost_nanos=?
                WHERE id=?
            """,
                (
                    status,
                    usage.model,
                    usage.system_fingerprint,
                    usage.prompt_tokens,
                    usage.cached_tokens,
                    usage.completion_tokens,
                    usage.cost_nanos,
                    call_id,
                ),
            )
