"""Hybrid knowledge retrieval: keyword ranking plus vector similarity, fused by reciprocal rank.

- `chunk_document` splits articles into overlapping passages that keep their source.
- `Embedder` is pluggable. `HashingEmbedder` is an offline, deterministic baseline (hashed word
  and character n-grams): it catches inflections and shared vocabulary but not true synonyms.
  Production swaps in a real embedding model behind the same interface.
- `InMemoryVectorIndex` for development; `PgVectorIndex` stores vectors in Postgres (pgvector) with
  row-level security per tenant.
- `HybridRetriever.search` has the same signature as `KnowledgeBase.search`, so the toolbox can
  use either.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol

from .knowledge import Chunk, Hit, KnowledgeBase

_WORD = re.compile(r"[a-z0-9]+")


def chunk_document(doc_id: str, title: str, text: str, source: str, *, public: bool = True,
                   max_chars: int = 700, overlap_sentences: int = 1) -> list[Chunk]:
    """Split on sentences, pack up to max_chars, carry the last sentence(s) into the next chunk."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n{2,}", text) if s.strip()]
    chunks: list[Chunk] = []
    current: list[str] = []
    for sentence in sentences:
        if current and len(" ".join([*current, sentence])) > max_chars:
            chunks.append(Chunk(f"{doc_id}#{len(chunks) + 1}", title, " ".join(current), source, public))
            current = current[-overlap_sentences:] if overlap_sentences else []
        current.append(sentence)
    if current:
        chunks.append(Chunk(f"{doc_id}#{len(chunks) + 1}" if chunks else doc_id, title, " ".join(current), source,
                            public))
    return chunks


class Embedder(Protocol):
    dim: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class HashingEmbedder:
    """Deterministic offline embedder: signed feature hashing of words and character trigrams."""

    def __init__(self, dim: int = 384) -> None:
        self.dim = dim

    def _features(self, text: str) -> Iterator[tuple[str, float]]:
        words = _WORD.findall(text.lower())
        for w in words:
            yield "w:" + w, 1.0
            padded = f"#{w}#"
            for i in range(len(padded) - 2):
                yield "c:" + padded[i:i + 3], 0.5
        for a, b in itertools.pairwise(words):
            yield f"b:{a}_{b}", 0.7

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out = []
        for text in texts:
            v = [0.0] * self.dim
            for feat, weight in self._features(text):
                h = int.from_bytes(hashlib.blake2b(feat.encode(), digest_size=8).digest(), "big")
                v[h % self.dim] += weight if (h >> 63) & 1 else -weight
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v])
        return out


class VectorIndex(Protocol):
    def add(self, chunks: Sequence[Chunk], vectors: Sequence[Sequence[float]]) -> None: ...

    def search(self, vector: Sequence[float], *, k: int, public_only: bool) -> list[tuple[Chunk, float]]: ...


class InMemoryVectorIndex:
    def __init__(self) -> None:
        self._rows: list[tuple[Chunk, list[float]]] = []

    def add(self, chunks: Sequence[Chunk], vectors: Sequence[Sequence[float]]) -> None:
        self._rows += [(c, list(v)) for c, v in zip(chunks, vectors, strict=True)]

    def search(self, vector: Sequence[float], *, k: int, public_only: bool) -> list[tuple[Chunk, float]]:
        scored = [(c, sum(a * b for a, b in zip(vector, v, strict=True))) for c, v in self._rows
                  if c.public or not public_only]
        return sorted(scored, key=lambda cv: -cv[1])[:k]


class PgVectorIndex:
    """pgvector-backed index. Cosine distance; tenant isolation by row-level security."""

    def __init__(self, dsn: str, tenant_id: str, dim: int) -> None:
        self._dsn, self.tenant_id, self.dim = dsn, tenant_id, dim

    @staticmethod
    def migrate(admin_dsn: str, dim: int) -> None:
        import psycopg

        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS kb_chunks (
                    tenant_id text NOT NULL, id text NOT NULL, title text NOT NULL, body text NOT NULL,
                    source text NOT NULL, public boolean NOT NULL, embedding vector({int(dim)}) NOT NULL,
                    PRIMARY KEY (tenant_id, id))""")
            conn.execute("ALTER TABLE kb_chunks ENABLE ROW LEVEL SECURITY")
            conn.execute("DROP POLICY IF EXISTS tenant_isolation ON kb_chunks")
            conn.execute("CREATE POLICY tenant_isolation ON kb_chunks "
                         "USING (tenant_id = current_setting('verita.tenant_id', true)) "
                         "WITH CHECK (tenant_id = current_setting('verita.tenant_id', true))")
            conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON kb_chunks TO verita_app")

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        import psycopg

        with psycopg.connect(self._dsn) as conn, conn.transaction():
            conn.execute("SELECT set_config('verita.tenant_id', %s, true)", (self.tenant_id,))
            yield conn

    @staticmethod
    def _vec(v: Sequence[float]) -> str:
        return "[" + ",".join(f"{x:.6f}" for x in v) + "]"

    def add(self, chunks: Sequence[Chunk], vectors: Sequence[Sequence[float]]) -> None:
        with self._tx() as conn:
            for c, v in zip(chunks, vectors, strict=True):
                conn.execute(
                    "INSERT INTO kb_chunks (tenant_id, id, title, body, source, public, embedding) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s::vector) ON CONFLICT (tenant_id, id) DO UPDATE SET "
                    "title = EXCLUDED.title, body = EXCLUDED.body, source = EXCLUDED.source, "
                    "public = EXCLUDED.public, embedding = EXCLUDED.embedding",
                    (self.tenant_id, c.id, c.title, c.text, c.source, c.public, self._vec(v)))

    def search(self, vector: Sequence[float], *, k: int, public_only: bool) -> list[tuple[Chunk, float]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT id, title, body, source, public, 1 - (embedding <=> %s::vector) AS sim FROM kb_chunks "
                "WHERE tenant_id = %s AND (public OR NOT %s) ORDER BY embedding <=> %s::vector LIMIT %s",
                (self._vec(vector), self.tenant_id, public_only, self._vec(vector), k)).fetchall()
        return [(Chunk(r[0], r[1], r[2], r[3], bool(r[4])), float(r[5])) for r in rows]


@dataclass
class HybridRetriever:
    keyword: KnowledgeBase
    index: VectorIndex
    embedder: Embedder
    rrf_k: int = 60
    min_similarity: float = 0.15

    @classmethod
    def build(cls, chunks: list[Chunk], embedder: Embedder | None = None,
              index: VectorIndex | None = None) -> HybridRetriever:
        emb = embedder or HashingEmbedder()
        idx = index or InMemoryVectorIndex()
        idx.add(chunks, emb.embed([f"{c.title}. {c.text}" for c in chunks]))
        return cls(KnowledgeBase(chunks), idx, emb)

    def search(self, query: str, *, k: int = 3, public_only: bool = True, min_score: float = 0.0) -> list[Hit]:
        keyword = self.keyword.search(query, k=10, public_only=public_only)
        vector = [(c, s) for c, s in self.index.search(self.embedder.embed([query])[0], k=10,
                                                       public_only=public_only) if s >= self.min_similarity]
        scores: dict[str, float] = {}
        chunks: dict[str, Chunk] = {}
        for rank, hit in enumerate(keyword):
            scores[hit.chunk.id] = scores.get(hit.chunk.id, 0.0) + 1.0 / (self.rrf_k + rank + 1)
            chunks[hit.chunk.id] = hit.chunk
        for rank, (chunk, _sim) in enumerate(vector):
            scores[chunk.id] = scores.get(chunk.id, 0.0) + 1.0 / (self.rrf_k + rank + 1)
            chunks[chunk.id] = chunk
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])[:k]
        return [Hit(chunks[cid], round(score, 5)) for cid, score in ranked if score > min_score]
