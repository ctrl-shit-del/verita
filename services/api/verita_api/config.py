"""Build gateway settings from the environment (shared by the API and the workspace).

Configuration (environment variables):
    VERITA_CONFIG        path to a JSON file: {"tenants": {"acme": "policies/fintech"},
                         "keys": [{"key": "...", "tenant": "acme", "principal": "support-bot", "scopes": ["agent"]}]}
                         A reviewer's key can also have "approval_limit": 15000 (rupees)
    VERITA_APPROVAL_LIMITS  optional JSON {"maya@lender": 50000}: limits by person, in every tenant.
                         Both only set a tenant's first limits. After that they are changed on the workspace's
                         Controls page by two admins, and these settings are ignored
    VERITA_DSN           Postgres DSN for the verita_app role (omit for in-memory, dev only)
    VERITA_ADMIN_DSN     optional; if set, the schema is applied at startup
    VERITA_SIGNING_KEY   hex Ed25519 private key (32 bytes). Omit only in dev: tokens die on restart.
    RAZORPAY_*           see verita_connectors.setup: the connector, and POST /v1/webhooks/razorpay
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from verita_connectors.setup import connectors_from_env, webhooks_from_env
from verita_connectors.webhooks import InMemoryWebhookEvents, WebhookEvents
from verita_gateway import (
    Gateway,
    GovernanceStore,
    InMemoryEvidenceStore,
    InMemoryGovernanceStore,
    InMemoryNonceStore,
    InMemoryRequestStore,
    PolicyRegistry,
    TokenSigner,
    TokenVerifier,
)
from verita_gateway.approvers import person
from verita_gateway.evidence import EvidenceStore
from verita_gateway.execution import RequestStore
from verita_gateway.tokens import NonceStore

from .app import ApiKey, Settings, hash_key

log = logging.getLogger("verita")


def first_limits(cfg: dict[str, Any], env: str) -> dict[str, dict[str, float]]:
    """Per tenant, the limits to start with. A limit on a key covers every key that person has in that tenant; the
    lowest one wins."""
    everyone = {person(who): float(cap) for who, cap in json.loads(env or "{}").items()}
    out = {}
    for tenant in cfg["tenants"]:
        limits = dict(everyone)
        for k in cfg["keys"]:
            if k["tenant"] == tenant and k.get("approval_limit") is not None:
                who = person(k["principal"])
                limits[who] = min(float(k["approval_limit"]), limits.get(who, float("inf")))
        out[tenant] = limits
    return out


def build_settings() -> Settings:
    cfg_path = os.environ.get("VERITA_CONFIG")
    cfg = json.loads(Path(cfg_path).read_text()) if cfg_path else {"tenants": {}, "keys": []}
    registries = {t: PolicyRegistry.from_directory(d) for t, d in cfg["tenants"].items()}
    keys = {hash_key(k["key"]): ApiKey(k["tenant"], k["principal"], frozenset(k["scopes"])) for k in cfg["keys"]}

    seed = os.environ.get("VERITA_SIGNING_KEY")
    if seed:
        signer = TokenSigner(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed)))
    else:
        log.warning("VERITA_SIGNING_KEY not set: using an ephemeral key (dev only)")
        signer = TokenSigner()

    dsn = os.environ.get("VERITA_DSN")
    store: RequestStore
    evidence: EvidenceStore
    nonces: NonceStore
    governance: GovernanceStore
    events: WebhookEvents
    if dsn:
        from verita_ledger import (
            PostgresEvidenceStore,
            PostgresGovernanceStore,
            PostgresNonceStore,
            PostgresRequestStore,
            PostgresWebhookEvents,
            migrate,
        )

        if admin := os.environ.get("VERITA_ADMIN_DSN"):
            migrate(admin)
        store, evidence, nonces = PostgresRequestStore(dsn), PostgresEvidenceStore(dsn), PostgresNonceStore(dsn)
        governance, events = PostgresGovernanceStore(dsn), PostgresWebhookEvents(dsn)
    else:
        log.warning("VERITA_DSN not set: in-memory stores (dev only, nothing persists)")
        store, evidence, nonces = InMemoryRequestStore(), InMemoryEvidenceStore(), InMemoryNonceStore()
        governance, events = InMemoryGovernanceStore(), InMemoryWebhookEvents()

    gateway = Gateway(registries=registries, store=store, evidence=evidence, signer=signer,
                      verifier=TokenVerifier(signer.public_key, nonces), governance=governance,
                      connectors=connectors_from_env(os.environ, sorted(registries)))
    for tenant, limits in first_limits(cfg, os.environ.get("VERITA_APPROVAL_LIMITS", "")).items():
        gateway.approvers.seed(tenant, limits)
    return Settings(gateway=gateway, evidence=evidence, api_keys=keys, token_ttl_seconds=signer.ttl_seconds,
                    routers=webhooks_from_env(os.environ, gateway, events))
