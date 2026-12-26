"""Retrieval quality: does the right article reach the top 3?

    make retrieval-eval        (also a section of `make live-check`; not a CI gate)

Reports recall@3 for the hashing baseline and, when the package is installed, for fastembed: once for the
hybrid search the agent uses, once for the vectors alone (which shows what the embedder itself adds).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import yaml

from verita_agent import Chunk, Embedder, FastEmbedEmbedder, HashingEmbedder, HybridRetriever

DATA = Path(__file__).resolve().parent / "data" / "retrieval.yaml"


def load() -> tuple[list[Chunk], list[tuple[str, str]]]:
    doc = yaml.safe_load(DATA.read_text(encoding="utf-8"))
    chunks = [Chunk(a["id"], a["title"], a["text"], f"https://help.example/{a['id']}") for a in doc["articles"]]
    questions = [(q["q"], q["expect"]) for q in doc["questions"]]
    unknown = {e for _, e in questions} - {c.id for c in chunks}
    if unknown:
        raise ValueError(f"questions expect articles that don't exist: {sorted(unknown)}")
    return chunks, questions


def evaluate(embedder: Embedder, k: int = 3) -> dict[str, Any]:
    chunks, questions = load()
    retriever = HybridRetriever.build(chunks, embedder)
    hybrid = vector = 0
    misses = []
    for question, expected in questions:
        got = [h.chunk.id for h in retriever.search(question, k=k)]
        near = [c.id for c, _ in retriever.index.search(embedder.embed([question])[0], k=k, public_only=True)]
        hybrid += expected in got
        vector += expected in near
        if expected not in got:
            misses.append({"question": question, "expected": expected, "got": got})
    n = len(questions)
    return {"questions": n, f"recall@{k}": round(hybrid / n, 3), f"vector_only_recall@{k}": round(vector / n, 3),
            "misses": misses}


def run() -> dict[str, dict[str, Any]]:
    report = {"hashing": evaluate(HashingEmbedder())}
    if importlib.util.find_spec("fastembed"):
        report["fastembed"] = evaluate(FastEmbedEmbedder())
    return report


def show(report: dict[str, dict[str, Any]]) -> None:
    for name, r in report.items():
        print(f"  {name:<10} recall@3 {r['recall@3']:.0%} hybrid, {r['vector_only_recall@3']:.0%} vectors only "
              f"({r['questions']} questions)")
        for m in r["misses"]:
            print(f"      missed: {m['question']!r} -> wanted {m['expected']}, got {', '.join(m['got']) or 'nothing'}")
    if "fastembed" not in report:
        print("  fastembed  skipped: not installed (pip install fastembed)")


if __name__ == "__main__":
    show(run())
    sys.exit(0)
