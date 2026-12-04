"""Small keyword-ranked knowledge base with citations.

Good enough to wire the runtime end to end; Phase 1 replaces the ranking with hybrid
(keyword + pgvector) retrieval and re-ranking behind the same interface.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "is", "are", "to", "of", "and", "or", "my", "i", "me", "for", "in", "on", "it", "how",
         "what", "do", "does", "can", "you", "your", "with", "be", "this", "that", "was", "will"}


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


@dataclass(frozen=True)
class Chunk:
    id: str
    title: str
    text: str
    source: str
    public: bool = True


@dataclass(frozen=True)
class Hit:
    chunk: Chunk
    score: float


class KnowledgeBase:
    def __init__(self, chunks: list[Chunk]) -> None:
        self._chunks = chunks
        self._tf = [Counter(_tokens(c.title + " " + c.text)) for c in chunks]
        df: Counter[str] = Counter()
        for tf in self._tf:
            df.update(tf.keys())
        n = max(len(chunks), 1)
        self._idf = {t: math.log(1 + n / d) for t, d in df.items()}

    def search(self, query: str, *, k: int = 3, public_only: bool = True, min_score: float = 0.5) -> list[Hit]:
        q = _tokens(query)
        hits = []
        for chunk, tf in zip(self._chunks, self._tf, strict=True):
            if public_only and not chunk.public:
                continue
            score = sum(self._idf.get(t, 0.0) * (1 + math.log(tf[t])) for t in q if tf.get(t))
            if score >= min_score:
                hits.append(Hit(chunk, round(score, 3)))
        return sorted(hits, key=lambda h: -h.score)[:k]
