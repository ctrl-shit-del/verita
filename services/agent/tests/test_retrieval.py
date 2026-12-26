"""Hybrid retrieval and the sentence-level claim check."""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from sandbox import ARTICLES, TENANT, build_world
from verita_agent import (
    Chunk,
    DimensionMismatch,
    FastEmbedEmbedder,
    HashingEmbedder,
    HybridRetriever,
    ModelTurn,
    PgVectorIndex,
    ScriptedProvider,
    Session,
    ToolCall,
    chunk_document,
    embedder_from_env,
)
from verita_agent.claimcheck import check
from verita_agent.runtime import UNSURE

SRC = [("kb-refund-time", ARTICLES[0].text), ("kb-failed-debit", ARTICLES[1].text)]


def call(name: str, **args: Any) -> ModelTurn:
    return ModelTurn(tool_calls=[ToolCall(id="t1", name=name, input=args)])


def ask(answer: str, query: str = "how long do refunds take") -> Any:
    w = build_world(ScriptedProvider([call("search_knowledge", query=query), ModelTurn(text=answer)]))
    return w.runtime.handle(Session(tenant_id=TENANT, customer_id="cust_asha"), query)


# ---- chunking and embedding --------------------------------------------------------------
def test_chunking_keeps_source_and_overlaps() -> None:
    text = " ".join(f"Sentence number {i} explains a rule about refunds and fees." for i in range(30))
    chunks = chunk_document("kb-x", "Refund rules", text, "https://h/x", max_chars=300)
    assert len(chunks) > 3 and all(c.source == "https://h/x" and len(c.text) <= 360 for c in chunks)
    first_last = chunks[0].text.split(". ")[-1]
    assert first_last.rstrip(".") in chunks[1].text  # one sentence of overlap carries context


def test_hashing_embedder_is_deterministic_and_normalised() -> None:
    e = HashingEmbedder(dim=128)
    a, b = e.embed(["refund my payment"])[0], HashingEmbedder(dim=128).embed(["refund my payment"])[0]
    assert a == b and abs(sum(x * x for x in a) - 1.0) < 1e-9


# ---- hybrid search -----------------------------------------------------------------------
def test_hybrid_ranks_the_right_article_first() -> None:
    h = HybridRetriever.build(ARTICLES)
    ids = [x.chunk.id for x in h.search("debited but the payment failed")]
    assert ids[0] == "kb-failed-debit"


def test_hybrid_never_returns_internal_articles_to_the_front_agent() -> None:
    h = HybridRetriever.build(ARTICLES)
    for q in ["refund approval limits", "manager approve up to 10,000", "internal ops limits"]:
        assert all(x.chunk.public for x in h.search(q))
    assert any(x.chunk.id == "kb-internal-limits" for x in h.search("refund approval limits", public_only=False))


def _pg() -> tuple[str, str] | None:
    admin = os.environ.get("VERITA_TEST_ADMIN_DSN", "postgresql://verita@/verita?host=/tmp&port=5433")
    app = os.environ.get("VERITA_TEST_APP_DSN", "postgresql://verita_app:verita_app@/verita?host=/tmp&port=5433")
    try:
        with psycopg.connect(admin, connect_timeout=2) as c:
            if not c.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'").fetchone():
                return None
        return admin, app
    except psycopg.OperationalError:
        return None


@pytest.mark.skipif(_pg() is None, reason="no Postgres with pgvector")
def test_pgvector_index_matches_in_memory_and_isolates_tenants() -> None:
    admin, app = _pg()  # type: ignore[misc]
    from verita_ledger import migrate

    migrate(admin)
    emb = HashingEmbedder()
    PgVectorIndex.migrate(admin, emb.dim)
    t1, t2 = f"t_{uuid.uuid4().hex[:8]}", f"t_{uuid.uuid4().hex[:8]}"
    pg = HybridRetriever.build(ARTICLES, emb, PgVectorIndex(app, t1, emb.dim))
    mem = HybridRetriever.build(ARTICLES, emb)
    for q in ["how long do refunds take", "change my EMI date", "money debited payment failed"]:
        assert [x.chunk.id for x in pg.search(q)] == [x.chunk.id for x in mem.search(q)]
    other = PgVectorIndex(app, t2, emb.dim)
    assert other.search(emb.embed(["refund"])[0], k=5, public_only=False) == []
    other.add([Chunk("kb-other", "Other tenant", "Their own refund text.", "x")], emb.embed(["refund text"]))
    assert all(c.id != "kb-other" for c, _ in pg.index.search(emb.embed(["refund text"])[0], k=10,
                                                                public_only=False))


@pytest.mark.skipif(_pg() is None, reason="no Postgres with pgvector")
def test_migrating_with_another_dimension_is_refused() -> None:
    admin, app = _pg()  # type: ignore[misc]
    from verita_ledger import migrate

    migrate(admin)
    PgVectorIndex.migrate(admin, HashingEmbedder().dim)
    with pytest.raises(DimensionMismatch, match=r"stores 384-dimensional vectors .* makes 128-dimensional"):
        PgVectorIndex.migrate(admin, HashingEmbedder(dim=128).dim)
    index = PgVectorIndex.for_embedder(app, "t_dim", HashingEmbedder())
    with pytest.raises(DimensionMismatch):
        index.search([0.1] * 128, k=1, public_only=True)


def test_index_and_embedder_must_agree() -> None:
    with pytest.raises(DimensionMismatch, match="384-dimensional vectors but the embedder makes 128"):
        HybridRetriever.build(ARTICLES, HashingEmbedder(dim=128), PgVectorIndex("unused", "t", 384))


# ---- choosing an embedder -----------------------------------------------------------------
class FakeFastEmbed:
    """Stands in for fastembed.TextEmbedding: a generator of vectors, no download."""

    def __init__(self, dim: int = 384) -> None:
        self._inner = HashingEmbedder(dim)

    def embed(self, texts: list[str]) -> Iterator[list[float]]:
        yield from self._inner.embed(texts)


def test_fastembed_embedder_behind_the_protocol() -> None:
    e = FastEmbedEmbedder(FakeFastEmbed())
    h = HybridRetriever.build(ARTICLES, e)
    assert h.min_similarity == e.min_similarity and h.search("change my EMI date")[0].chunk.id == "kb-emi-date"
    with pytest.raises(ValueError, match="384-dimensional"):
        FastEmbedEmbedder(FakeFastEmbed(dim=64)).embed(["x"])


def test_embedder_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    assert isinstance(embedder_from_env({}), HashingEmbedder)
    assert isinstance(embedder_from_env({"VERITA_EMBEDDER": "hashing"}), HashingEmbedder)
    with pytest.raises(ValueError, match="unknown embedder"):
        embedder_from_env({"VERITA_EMBEDDER": "word2vec"})
    monkeypatch.setitem(sys.modules, "fastembed", None)  # as if it isn't installed
    with pytest.raises(RuntimeError, match="pip install fastembed"):
        embedder_from_env({"VERITA_EMBEDDER": "fastembed"})


# ---- claim check -------------------------------------------------------------------------
@pytest.mark.parametrize(("sentence", "kept"), [
    ("Instant refunds usually arrive within minutes; otherwise banks take 5-7 working days.", True),
    ("Banks take 5 to 7 working days to credit the amount.", True),
    ("Refunds take 3 working days.", False),                       # wrong number
    ("Refunds are not initiated immediately.", False),             # flipped negation
    ("You will also receive a Rs 500 goodwill voucher.", False),   # invented benefit
    ("Is there anything else I can help with?", True),             # not a claim
])
def test_claim_check_sentences(sentence: str, kept: bool) -> None:
    v = check(sentence, SRC).verdicts[0]
    assert (v.supported or not v.claim) is kept, v.reason


def test_runtime_drops_unsupported_sentence_and_keeps_the_rest() -> None:
    r = ask("Instant refunds usually arrive within minutes; otherwise banks take 5-7 working days. "
            "As an apology we will also waive your next EMI.")
    assert "5-7 working days" in r.text and "waive" not in r.text
    assert r.dropped_claims and "waive" in r.dropped_claims[0]["sentence"]
    assert r.citations


def test_runtime_answers_unsure_when_nothing_is_supported() -> None:
    r = ask("Refunds always take exactly 2 days and you get 1,000 bonus points.")
    assert r.text == UNSURE and r.citations == [] and len(r.dropped_claims) == 1


def test_supported_answer_passes_untouched() -> None:
    answer = "Refunds are initiated immediately. Instant refunds usually arrive within minutes."
    r = ask(answer)
    assert r.text == answer and r.dropped_claims == []
