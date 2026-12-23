"""Bounded local semantic retrieval with reciprocal-rank fusion."""

import hashlib
import json
import math
import sqlite3
import struct
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from .model import DEFAULT_BASE_URL, ModelError, _read_bounded, _RejectRedirects
from .retrieval import IndexedHit, RepositoryIndex

SEMANTIC_LIMIT = 128
BATCH = 8
TEXT_LIMIT = 4096


class OllamaEmbedding:
    def __init__(self, model: str):
        if not model or model.lower().endswith((":cloud", "-cloud")) or "/" in model:
            raise ValueError("Choose an installed local Ollama embedding model")
        self.model = model
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _RejectRedirects(),
        )
        catalog = self.request("/api/tags")
        accepted = {model, model + ":latest"}
        try:
            self.version = next(
                item["digest"]
                for item in catalog["models"]
                if item.get("name") in accepted
                and not item.get("remote_host")
                and not item.get("remote_model")
            )
        except (KeyError, StopIteration, TypeError):
            raise ValueError(
                "Embedding model is not available in the local Ollama catalog"
            ) from None

    def request(self, path: str, payload: dict | None = None) -> dict:
        arguments = {}
        if payload is not None:
            arguments = {
                "data": json.dumps(payload).encode(),
                "headers": {"Content-Type": "application/json"},
                "method": "POST",
            }
        url = urllib.request.Request(DEFAULT_BASE_URL + path, **arguments)
        try:
            with self.opener.open(url, timeout=30) as response:
                data = json.loads(_read_bounded(response))
        except urllib.error.HTTPError as error:
            error.close()
            raise ModelError(
                f"Local embedding endpoint returned HTTP {error.code}"
            ) from None
        except (OSError, UnicodeError, ValueError):
            raise ModelError(
                "Local embedding endpoint unavailable or invalid"
            ) from None
        if not isinstance(data, dict):
            raise ModelError("Invalid Ollama embedding response")
        return data

    def embed(self, texts: list[str]) -> list[list[float]]:
        response = self.request(
            "/api/embed",
            {"model": self.model, "input": texts, "truncate": True},
        )
        vectors = response.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise ModelError("Ollama returned the wrong number of embeddings")
        return [_normalize(vector) for vector in vectors]


def _normalize(vector: list[float]) -> list[float]:
    if (
        not isinstance(vector, list)
        or not 1 <= len(vector) <= 4096
        or any(
            type(value) not in {int, float} or not math.isfinite(value)
            for value in vector
        )
    ):
        raise ValueError("Invalid embedding vector")
    scale = math.hypot(*vector)
    if not scale:
        raise ValueError("Zero-length embedding vector")
    return [value / scale for value in vector]


def _cache_vectors(
    path: Path,
    version: str,
    documents: list[str],
    embed: Callable[[list[str]], list[list[float]]],
) -> list[list[float]]:
    keys = [hashlib.sha256(text.encode()).hexdigest() for text in documents]
    with closing(sqlite3.connect(path)) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS vectors (
                key TEXT NOT NULL,
                version TEXT NOT NULL,
                vector BLOB NOT NULL,
                PRIMARY KEY (key, version)
            )
        """)
        rows = dict(
            db.execute("SELECT key, vector FROM vectors WHERE version = ?", (version,))
        )
    values = {}
    for key in set(keys) & rows.keys():
        packed = rows[key]
        values[key] = list(struct.unpack(f"<{len(packed) // 4}f", packed))
    missing = dict(
        (key, text)
        for key, text in zip(keys, documents, strict=True)
        if key not in values
    )
    wanted = list(missing)
    for offset in range(0, len(wanted), BATCH):
        batch = wanted[offset : offset + BATCH]
        vectors = embed([missing[key] for key in batch])
        values.update(
            (key, _normalize(vector))
            for key, vector in zip(batch, vectors, strict=True)
        )
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM vectors")
        db.executemany(
            "INSERT INTO vectors VALUES (?, ?, ?)",
            [
                (key, version, struct.pack(f"<{len(vector)}f", *vector))
                for key, vector in values.items()
            ],
        )
    return [values[key] for key in keys]


def hybrid_search(
    index: RepositoryIndex,
    query: str,
    limit: int,
    embedding: OllamaEmbedding,
) -> list[IndexedHit]:
    lexical = index.query(query, min(64, SEMANTIC_LIMIT))
    if not query.strip():
        return []
    corpus = list(dict.fromkeys(lexical + index.corpus(SEMANTIC_LIMIT)))[
        :SEMANTIC_LIMIT
    ]
    if not corpus:
        return []
    query_vector = embedding.embed([query[:TEXT_LIMIT]])[0]
    documents = [
        f"{hit.path}\n{hit.symbol or ''}\n{hit.text}"[:TEXT_LIMIT] for hit in corpus
    ]
    vectors = _cache_vectors(
        index.path.with_suffix(".vectors.sqlite"),
        embedding.version,
        documents,
        embedding.embed,
    )
    if any(len(vector) != len(query_vector) for vector in vectors):
        raise ValueError("Embedding dimensions changed for the selected model")
    distances = {
        hit: math.fsum(a * b for a, b in zip(query_vector, vector, strict=True))
        for hit, vector in zip(corpus, vectors, strict=True)
    }
    semantic = sorted(corpus, key=distances.__getitem__, reverse=True)
    scores: dict[IndexedHit, float] = {}
    for ranking in (lexical, semantic):
        for rank, hit in enumerate(ranking, start=1):
            scores[hit] = scores.get(hit, 0) + 1 / (60 + rank)
    return sorted(scores, key=scores.__getitem__, reverse=True)[:limit]
