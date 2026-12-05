"""Sentence-level claim check: every factual sentence the model writes must be backed by a source.

Checks per sentence, against the passages the model was given:
- numbers: every number in the sentence must appear in the supporting passage (a wrong
  "3 days" against a source that says "5-7 days" is dropped);
- support: enough of the sentence's content words must appear in one passage;
- negation: a sentence that negates what the passage says (or the reverse) is dropped.

Questions, greetings and short conversational lines are not factual claims and pass. This is
a conservative, deterministic checker; an entailment model can replace `check_sentence`
behind the same interface.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_SENT = re.compile(r"(?<=[.!?])\s+|\n+")
_WORD = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)?")
_NUM = re.compile(r"\d+(?:[.,]\d+)?(?:\s*(?:-|to|\u2013)\s*\d+(?:[.,]\d+)?)?")
_NEG = {"not", "no", "never", "cannot", "can't", "won't", "isn't", "aren't", "doesn't", "don't", "didn't",
        "without", "unable"}
_STOP = {"the", "a", "an", "is", "are", "to", "of", "and", "or", "your", "you", "it", "in", "on", "for", "be",
         "will", "can", "this", "that", "with", "by", "we", "our", "us", "as", "at", "if", "so", "usually",
         "within", "from", "into", "may", "would", "should", "please", "also", "just", "then", "once"}
_CHAT = re.compile(r"^(hi|hello|hey|dear|thanks|thank you|sure|of course|happy to help|i can help|let me|"
                   r"is there anything|anything else|i'm not sure|i am not sure|sorry|i'm sorry|we're sorry|"
                   r"i apologi[sz]e|we apologi[sz]e|i understand|we understand|best|regards|warm regards|"
                   r"kind regards|cheers)\b", re.IGNORECASE)


# Commitments a reply must never make unless a source states them. Tenants add their own domain
# terms (for example the names of money-back actions) through the `commitments` argument.
DEFAULT_COMMITMENTS = ("waiv", "compensat", "voucher", "cashback", "bonus", "discount", "free", "guarante", "credit",
                       "revers", "cancel", "approv", "exempt", "forgiv", "goodwill", "gift", "upgrad")


def _promises(words: set[str], commitments: tuple[str, ...]) -> set[str]:
    return {w for w in words if w.startswith(commitments)}


def _stem(w: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            return w[: -len(suffix)]
    return w


def _content(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(text.lower()) if w not in _STOP and not w.isdigit()}


def _numbers(text: str) -> set[str]:
    return {re.sub(r"\s*(?:to|\u2013)\s*", "-", re.sub(r"\s+", "", n)).replace(",", "") for n in _NUM.findall(text)}


def _negated(text: str) -> bool:
    words = set(re.findall(r"[a-z']+", text.lower()))
    return bool(words & _NEG)


def content_words(text: str) -> set[str]:
    return _content(text)


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT.split(text.strip()) if s.strip()]


def is_claim(sentence: str) -> bool:
    s = sentence.strip()
    if s.endswith("?"):
        return False
    content = _content(s)
    if _CHAT.match(s) and not _numbers(s) and len(content) <= 3:
        return False  # greeting, apology or sign-off with nothing factual attached
    return len(content) >= 3 or bool(_numbers(s))


@dataclass
class SentenceVerdict:
    sentence: str
    claim: bool
    supported: bool
    source_id: str | None = None
    reason: str = ""


@dataclass
class ClaimReport:
    verdicts: list[SentenceVerdict] = field(default_factory=list)

    @property
    def kept_text(self) -> str:
        return " ".join(v.sentence for v in self.verdicts if v.supported or not v.claim)

    @property
    def dropped(self) -> list[SentenceVerdict]:
        return [v for v in self.verdicts if v.claim and not v.supported]

    @property
    def supported_claims(self) -> int:
        return sum(1 for v in self.verdicts if v.claim and v.supported)


def check_sentence(sentence: str, sources: list[tuple[str, str]], min_overlap: float = 0.6,
                   commitments: tuple[str, ...] = DEFAULT_COMMITMENTS) -> SentenceVerdict:
    if not is_claim(sentence):
        return SentenceVerdict(sentence, claim=False, supported=True)
    words = _content(sentence)
    nums = _numbers(sentence)
    best: tuple[float, str, str] | None = None
    for sid, text in sources:
        overlap = len(words & _content(text)) / max(len(words), 1)
        if best is None or overlap > best[0]:
            best = (overlap, sid, text)
    if best is None:
        return SentenceVerdict(sentence, True, False, None, "no source")
    overlap, sid, text = best
    if nums - _numbers(text):
        return SentenceVerdict(sentence, True, False, sid, f"number not in source: {sorted(nums - _numbers(text))}")
    if overlap < min_overlap:
        return SentenceVerdict(sentence, True, False, sid, f"weak support ({overlap:.0%} of content words)")
    missing = _promises(words, commitments) - _content(text)
    if missing:
        return SentenceVerdict(sentence, True, False, sid, f"commitment not in source: {sorted(missing)}")
    # negation is compared with the closest sentence of the passage, not the whole passage
    closest = max(split_sentences(text) or [text], key=lambda t: len(words & _content(t)))
    if _negated(sentence) != _negated(closest):
        return SentenceVerdict(sentence, True, False, sid, "negation does not match the source")
    return SentenceVerdict(sentence, True, True, sid)


def check(answer: str, sources: list[tuple[str, str]],
          commitments: tuple[str, ...] = DEFAULT_COMMITMENTS) -> ClaimReport:
    return ClaimReport([check_sentence(s, sources, commitments=commitments) for s in split_sentences(answer)])
