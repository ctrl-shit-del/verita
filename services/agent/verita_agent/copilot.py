"""Copilot for the team working tickets: find records fast, draft grounded replies.

Record search spans the tenant's systems through small source adapters (customers and their
records, tickets, gateway requests, help articles including internal ones). Drafts are written
only from public articles and the customer's own records; every factual sentence is checked
against those sources before the agent sees it, and again when they send. Internal guidance is
shown to the agent separately and never used as a draft source.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import claimcheck
from .provider import ModelProvider, ProviderError

_WORD = re.compile(r"[a-z0-9_]+")
_STOP = {"the", "a", "an", "is", "are", "to", "of", "and", "or", "my", "for", "in", "on", "with", "me", "i", "it",
         "was", "has", "have", "do", "does", "did", "what", "how", "why", "when", "can", "you", "your", "our"}


def _tokens(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP}


@dataclass
class RecordHit:
    kind: str  # customer | payment | ticket | request | article
    id: str
    title: str
    snippet: str
    score: float
    customer_id: str | None = None
    internal: bool = False
    fields: dict[str, Any] = field(default_factory=dict)


class RecordSource(Protocol):
    kind: str

    def search(self, query: str, limit: int) -> list[RecordHit]: ...


def score(query: str, text: str, record_id: str) -> float:
    q = query.strip().lower()
    if q and q == record_id.lower():
        return 10.0
    qt = _tokens(query)
    if not qt:
        return 0.0
    tt = _tokens(text)
    exact_id = 5.0 if any(t == record_id.lower() for t in qt) else 0.0
    return exact_id + len(qt & tt) / len(qt)


class DirectorySource:
    """Customers and their records, from a directory that offers `search(query)` candidates."""

    kind = "customer"

    def __init__(self, directory: Any) -> None:
        self.directory = directory

    def search(self, query: str, limit: int) -> list[RecordHit]:
        hits = []
        for r in self.directory.search(query):
            s = score(query, r["text"], r["id"])
            if s > 0:
                hits.append(RecordHit(r["kind"], r["id"], r["title"], r["text"], s, r.get("customer_id")))
        return sorted(hits, key=lambda h: -h.score)[:limit]


class TicketSource:
    kind = "ticket"

    def __init__(self, helpdesk: Any, customer_for_email: Callable[[str], str | None], window: int = 200) -> None:
        self.helpdesk, self.customer_for_email, self.window = helpdesk, customer_for_email, window

    def search(self, query: str, limit: int) -> list[RecordHit]:
        hits = []
        for t in self.helpdesk.recent_tickets(self.window):
            text = f"{t.id} {t.subject} {t.description} {' '.join(t.notes)} {t.requester_email} {' '.join(t.tags)}"
            s = score(query, text, t.id)
            if s > 0:
                hits.append(RecordHit("ticket", t.id, t.subject, t.description[:200], s,
                                      self.customer_for_email(t.requester_email),
                                      fields={"status": t.status.value, "priority": int(t.priority)}))
        return sorted(hits, key=lambda h: -h.score)[:limit]


class RequestSource:
    kind = "request"

    def __init__(self, gateway: Any, tenant_id: str, window: int = 500) -> None:
        self.gateway, self.tenant_id, self.window = gateway, tenant_id, window

    def search(self, query: str, limit: int) -> list[RecordHit]:
        hits = []
        for r in self.gateway.list_requests(self.tenant_id, limit=self.window):
            req = r.request
            text = f"{req.request_id} {req.action} {req.subject} {' '.join(map(str, req.args.values()))} " \
                   f"{r.state.value} {r.decision.matched_clause or ''}"
            s = score(query, text, req.request_id)
            if s > 0:
                hits.append(RecordHit("request", req.request_id, f"{req.action} · {r.state.value}",
                                      r.decision.rationale, s, req.subject,
                                      fields={"amount": req.args.get("amount"), "state": r.state.value}))
        return sorted(hits, key=lambda h: -h.score)[:limit]


class KnowledgeSource:
    kind = "article"

    def __init__(self, retriever: Any) -> None:
        self.retriever = retriever

    def search(self, query: str, limit: int) -> list[RecordHit]:
        return [RecordHit("article", h.chunk.id, h.chunk.title, h.chunk.text[:220], h.score * 30, None,
                          internal=not h.chunk.public, fields={"source": h.chunk.source})
                for h in self.retriever.search(query, k=limit, public_only=False)]


@dataclass
class Draft:
    text: str
    flagged: list[dict[str, str]]  # sentences without support: shown to the agent, not silently removed
    sources: list[dict[str, str]]  # what the draft may rely on (public articles, the customer's records)
    agent_notes: list[dict[str, str]]  # internal guidance for the agent only
    generated_by: str


@dataclass
class ReplyCheck:
    unsupported: list[dict[str, str]]
    mentions_internal: bool

    def facts(self) -> dict[str, Any]:
        return {"author": {"kind": "human"},
                "draft": {"unsupported_claims": len(self.unsupported), "mentions_internal": self.mentions_internal}}


DRAFT_SYSTEM = """You draft replies for a customer-support agent at {company}. The agent will review and send it.
Write to the customer in plain, warm language, at most 120 words, no markdown.
Use ONLY facts from SOURCES. If SOURCES don't answer the question, say the team will check and follow up.
Never promise money back, waivers, compensation or timelines that SOURCES don't state.
End with the sign-off line exactly as given."""


def _signature_split(text: str) -> tuple[str, str]:
    """Separate a trailing sign-off block (short lines after the last blank line) from the body."""
    body, sep, tail = text.rstrip().rpartition("\n\n")
    lines = [ln for ln in tail.splitlines() if ln.strip()]
    if sep and 0 < len(lines) <= 3 and all(len(ln.split()) <= 6 and not re.search(r"\d", ln) for ln in lines):
        return body, tail
    return text, ""


class Copilot:
    def __init__(self, *, tenant_id: str, sources: Sequence[RecordSource], directory: Any, helpdesk: Any,
                 retriever: Any, gateway: Any, provider: ModelProvider | None = None, company: str = "our company",
                 signature: str = "", commitments: tuple[str, ...] = ()) -> None:
        self.tenant_id, self.sources, self.directory = tenant_id, list(sources), directory
        self.helpdesk, self.retriever, self.gateway = helpdesk, retriever, gateway
        self.provider, self.company = provider, company
        self.signature = signature or f"Best regards,\n{company} support"
        self.commitments = claimcheck.DEFAULT_COMMITMENTS + tuple(commitments)

    # ---- search -----------------------------------------------------------------
    def search(self, query: str, limit: int = 8) -> dict[str, list[RecordHit]]:
        groups: dict[str, list[RecordHit]] = {}
        if not query.strip():
            return groups
        for src in self.sources:
            for hit in src.search(query, limit):
                groups.setdefault(hit.kind, []).append(hit)
        for kind in groups:
            groups[kind] = sorted(groups[kind], key=lambda h: -h.score)[:limit]
        order = ["customer", "payment", "ticket", "request", "article"]
        return dict(sorted(groups.items(), key=lambda kv: (order.index(kv[0]) if kv[0] in order else 99,
                                                             -kv[1][0].score)))

    # ---- customer view -------------------------------------------------------------
    def customer(self, customer_id: str) -> dict[str, Any]:
        profile = self.directory.profile(customer_id)
        tickets = [t for t in self.helpdesk.recent_tickets(200) if t.requester_email == profile["email"]]
        requests = [r for r in self.gateway.list_requests(self.tenant_id, limit=500)
                    if r.request.subject == customer_id]
        return {"id": customer_id, "profile": profile, "records": self.directory.records(customer_id),
                "tickets": tickets, "requests": requests}

    # ---- drafting ---------------------------------------------------------------------
    def _record_passages(self, customer_id: str) -> list[tuple[str, str]]:
        p = self.directory.profile(customer_id)
        out = [(f"record:{customer_id}", f"{p['name']} has a {p.get('plan', 'account')} with us, in "
                                         f"{p.get('standing', 'good')} standing, customer since "
                                         f"{p.get('member_since', '')}.")]
        for r in self.directory.records(customer_id):
            rid = r.get("payment_id") or r.get("id") or "record"
            amount = r.get("amount")
            shown = f"{amount:,}" if isinstance(amount, int | float) else amount
            status = {"captured": "was received", "failed": "failed"}.get(
                str(r.get("status")), f"is {r.get('status')}")
            note = f" ({r['note']})" if r.get("note") else ""
            out.append((f"record:{rid}", f"Payment {rid} of Rs {shown} {status}{note}."))
        for rq in self.gateway.list_requests(self.tenant_id, limit=500):
            if rq.request.subject == customer_id:
                amount = rq.request.args.get("amount")
                state = {"executed": "completed", "awaiting_approval": "waiting for approval",
                         "escalated": "with our team", "rejected": "declined",
                         "reversed_by_provider": "not completed: it failed at the bank afterwards",
                         }.get(rq.state.value, rq.state.value)
                out.append((f"record:{rq.request.request_id}",
                            f"Your {rq.request.action.replace('_', ' ')} request"
                            f"{f' for Rs {amount}' if amount is not None else ''} is {state}."))
        return out

    def sources_for(self, customer_id: str, question: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """(public sources a reply may rely on, internal notes for the agent only)."""
        hits = self.retriever.search(question, k=4, public_only=False) if question.strip() else []
        public = [(h.chunk.id, h.chunk.text) for h in hits if h.chunk.public]
        internal = [(h.chunk.id, h.chunk.text) for h in hits if not h.chunk.public]
        return public + self._record_passages(customer_id), internal

    def draft(self, customer_id: str, question: str) -> Draft:
        sources, internal = self.sources_for(customer_id, question)
        name = str(self.directory.profile(customer_id).get("name", "")).split(" ")[0]
        text, by = "", "template"
        if self.provider is not None:
            listing = "\n".join(f"[{sid}] {txt}" for sid, txt in sources)
            msg = (f"SOURCES:\n{listing}\n\nCUSTOMER MESSAGE:\n{question}\n\nCustomer first name: {name}\n"
                   f"Sign-off line:\n{self.signature}")
            try:
                turn = self.provider.complete(DRAFT_SYSTEM.format(company=self.company),
                                              [{"role": "user", "content": msg}], [])
                text, by = turn.text.strip(), "model"
            except ProviderError:
                text = ""  # model unavailable: the template below still gives the agent a grounded draft
        if not text:
            text = self._template(name, question, sources)
            by = "template"
        body, sig = _signature_split(text)
        report = claimcheck.check(body, sources, self.commitments)
        flagged = [{"sentence": v.sentence, "reason": v.reason} for v in report.dropped]
        return Draft(text=body.strip() + ("\n\n" + sig.strip() if sig else "\n\n" + self.signature),
                     flagged=flagged,
                     sources=[{"id": sid, "text": txt} for sid, txt in sources],
                     agent_notes=[{"id": sid, "text": txt} for sid, txt in internal], generated_by=by)

    def _template(self, name: str, question: str, sources: list[tuple[str, str]]) -> str:
        article = next((t for sid, t in sources if not sid.startswith("record:")), None)
        mentioned = [t for sid, t in sources if sid.startswith("record:") and sid[7:].lower() in question.lower()]
        parts = [f"Hi {name}," if name else "Hello,", "", "Thanks for reaching out."]
        if mentioned:
            parts.append(" ".join(mentioned))
        if article:
            parts.append(" ".join(claimcheck.split_sentences(article)[:2]))
        else:
            parts.append("Our team will check this and get back to you.")
        return "\n".join(parts)

    def check_reply(self, customer_id: str, question: str, body: str) -> ReplyCheck:
        """Recomputed at send time from the server's own sources; the browser's claims are not trusted."""
        sources, _ = self.sources_for(customer_id, question)
        text, _ = _signature_split(body)
        report = claimcheck.check(text, sources, self.commitments)
        unsupported = [{"sentence": v.sentence, "reason": v.reason} for v in report.dropped]
        return ReplyCheck(unsupported, any(self._quotes_internal(s) for s in claimcheck.split_sentences(text)))

    def _quotes_internal(self, sentence: str) -> bool:
        words = claimcheck.content_words(sentence)
        if len(words) < 3:
            return False
        for h in self.retriever.search(sentence, k=3, public_only=False):
            if not h.chunk.public and len(words & claimcheck.content_words(h.chunk.text)) / len(words) >= 0.6:
                return True
        return False
