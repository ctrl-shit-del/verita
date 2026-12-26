"""The layouts Verita reads out of the box. Add yours to BUILTIN; see docs/parsers.md."""

from __future__ import annotations

from ..parsers import Parser, ParserRegistry
from .samples import SAMPLES

BUILTIN: list[Parser] = [*SAMPLES]


def default_registry() -> ParserRegistry:
    return ParserRegistry(BUILTIN)
