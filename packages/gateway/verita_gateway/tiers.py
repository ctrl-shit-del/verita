"""Tier combination: every input can only make a decision stricter."""

from __future__ import annotations

from .models import Tier


def combine(class_floor: Tier, policy_tier: Tier, trust_floor: Tier) -> Tier:
    return Tier(max(class_floor, policy_tier, trust_floor))
