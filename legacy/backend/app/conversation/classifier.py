from __future__ import annotations

import math
import re
import csv
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def canonical_utterances() -> list[tuple[str, str]]:
    """
    UTTERANCE_BANK.csv is the shared seed for retrieval and eval coverage.
    Keeping this file-backed prevents the demo classifier and harness from drifting.
    """
    bank = Path(__file__).resolve().parents[2] / "UTTERANCE_BANK.csv"
    with bank.open("r", encoding="utf-8", newline="") as f:
        rows = csv.DictReader(f)
        return [(r["ground_truth_intent"], r["utterance"]) for r in rows]


@dataclass
class IntentResult:
    intent: str
    confidence: float
    candidates: list[dict]


def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def vectorize(text: str) -> Counter:
    return Counter(tokenize(text))


def cosine(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    dot = sum(a[k] * b.get(k, 0) for k in a)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


def classify_intent(utterance: str) -> IntentResult:
    query = vectorize(utterance)
    by_intent: dict[str, float] = {}
    for intent, example in canonical_utterances():
        score = cosine(query, vectorize(example))
        by_intent[intent] = max(by_intent.get(intent, 0.0), score)
    ranked = sorted(by_intent.items(), key=lambda x: x[1], reverse=True)
    top_intent, raw = ranked[0]
    confidence = min(1.0, round(raw * 1.25, 3))
    return IntentResult(
        intent=top_intent,
        confidence=confidence,
        candidates=[{"intent": i, "confidence": round(min(1.0, s * 1.25), 3)} for i, s in ranked],
    )
