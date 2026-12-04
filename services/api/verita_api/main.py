"""Run the API: `uvicorn verita_api.main:app`.

Configuration (environment variables):
    VERITA_CONFIG        path to a JSON file: {"tenants": {"acme": "policies/fintech"},
                         "keys": [{"key": "...", "tenant": "acme", "principal": "support-bot", "scopes": ["agent"]}]}
    VERITA_DSN           Postgres DSN for the verita_app role (omit for in-memory, dev only)
    VERITA_ADMIN_DSN     optional; if set, the schema is applied at startup
    VERITA_SIGNING_KEY   hex Ed25519 private key (32 bytes). Omit only in dev: tokens die on restart.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI

from verita_gateway import (
    Gateway,
    InMemoryEvidenceStore,
    InMemoryNonceStore,
    InMemoryRequestStore,
    PolicyRegistry,
    TokenSigner,
    TokenVerifier,
)
from verita_gateway.evidence import EvidenceStore
from verita_gateway.execution import RequestStore
from verita_gateway.tokens import NonceStore

from .app import ApiKey, Settings, create_app, hash_key

log = logging.getLogger("verita")


def build_app() -> FastAPI:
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
    if dsn:
        from verita_ledger import PostgresEvidenceStore, PostgresNonceStore, PostgresRequestStore, migrate

        if admin := os.environ.get("VERITA_ADMIN_DSN"):
            migrate(admin)
        store, evidence, nonces = PostgresRequestStore(dsn), PostgresEvidenceStore(dsn), PostgresNonceStore(dsn)
    else:
        log.warning("VERITA_DSN not set: in-memory stores (dev only, nothing persists)")
        store, evidence, nonces = InMemoryRequestStore(), InMemoryEvidenceStore(), InMemoryNonceStore()

    gateway = Gateway(registries=registries, store=store, evidence=evidence, signer=signer,
                      verifier=TokenVerifier(signer.public_key, nonces))
    return create_app(Settings(gateway=gateway, evidence=evidence, api_keys=keys,
                               token_ttl_seconds=signer.ttl_seconds))


app = build_app()
