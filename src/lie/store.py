"""Append-only run journal with transactional transitions."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

TRANSITIONS = {
    None: {"received"},
    "received": {"baselining", "failed"},
    "baselining": {"diagnosing", "baseline_rejected", "failed"},
    "baseline_rejected": {"failed"},
    "diagnosing": {"verifying", "proposal_rejected", "failed"},
    "proposal_rejected": {"diagnosing", "failed"},
    "verifying": {"tested", "awaiting_approval", "failed"},
    "tested": {"diagnosing", "awaiting_approval", "failed"},
    "awaiting_approval": {"complete"},
}


RECOVERABLE = {
    "baselining",
    "diagnosing",
    "verifying",
    "tested",
    "recovering",
    "paused",
    "proposal_rejected",
}
for state in RECOVERABLE:
    TRANSITIONS.setdefault(state, set()).update({"recovering", "cancelled", "paused"})
TRANSITIONS["recovering"].update({"baselining", "failed"})
TRANSITIONS["received"].add("cancelled")


class Journal:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    payload TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS reviews (
                    sequence INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    patch_digest TEXT NOT NULL,
                    result TEXT NOT NULL,
                    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute(
                "CREATE INDEX IF NOT EXISTS events_run ON events(run_id, sequence)"
            )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        try:
            yield db
        finally:
            db.close()

    def advance(self, run_id: str, state: str, **payload) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT state FROM events WHERE run_id = ? ORDER BY sequence DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if state not in TRANSITIONS.get(previous[0] if previous else None, set()):
                raise ValueError(f"Invalid transition to {state}")
            db.execute(
                "INSERT INTO events(run_id, state, payload) VALUES (?, ?, ?)",
                (run_id, state, json.dumps(payload)),
            )
            db.commit()

    def history(self, run_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT state, at, payload FROM events WHERE run_id = ? ORDER BY sequence",
                (run_id,),
            ).fetchall()
        return [
            {"state": state, "at": at, "data": json.loads(payload)}
            for state, at, payload in rows
        ]

    def recent_runs(self, limit: int = 100) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                """
                WITH newest AS (
                    SELECT run_id, MAX(sequence) AS sequence
                    FROM events GROUP BY run_id ORDER BY sequence DESC LIMIT ?
                )
                SELECT events.run_id, events.state, events.at
                FROM newest JOIN events ON events.sequence = newest.sequence
                ORDER BY events.sequence DESC
                """,
                (limit,),
            ).fetchall()
        return [{"id": run_id, "state": state, "at": at} for run_id, state, at in rows]

    def record_review(self, run_id: str, model: str, digest: str, review: dict) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO reviews(run_id, model, patch_digest, result) VALUES (?, ?, ?, ?)",
                (run_id, model, digest, json.dumps(review)),
            )

    def reviews(self, run_id: str) -> list[dict]:
        with self.connect() as db:
            records = db.execute(
                "SELECT model, patch_digest, result, at FROM reviews WHERE run_id = ? ORDER BY sequence",
                (run_id,),
            ).fetchall()
        return [
            {"model": model, "digest": digest, "result": json.loads(review), "at": at}
            for model, digest, review, at in records
        ]
