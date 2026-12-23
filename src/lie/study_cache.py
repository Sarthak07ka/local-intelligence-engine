"""Persistent cache for content-addressed repository study module summaries."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

CACHE_VERSION = "module-summary-v1"


def make_cache_key(model: str, module: str, digest: str) -> str:
    material = json.dumps(
        [CACHE_VERSION, model, module, digest],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


class StudyCache:
    """SQLite-backed cache keyed by model, module and content digest."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS module_summaries (
                    cache_key TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    module TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    stored_at REAL NOT NULL
                )
                """
            )

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path)
        try:
            yield db
        finally:
            db.close()

    def get(self, cache_key: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT summary FROM module_summaries WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def put(
        self,
        cache_key: str,
        *,
        model: str,
        module: str,
        digest: str,
        summary: dict[str, Any],
    ) -> None:
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO module_summaries(cache_key, model, module, digest, summary, stored_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    model = excluded.model,
                    module = excluded.module,
                    digest = excluded.digest,
                    summary = excluded.summary,
                    stored_at = excluded.stored_at
                """,
                (
                    cache_key,
                    model,
                    module,
                    digest,
                    json.dumps(summary, ensure_ascii=False),
                    time.time(),
                ),
            )
            db.commit()
