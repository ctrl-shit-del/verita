"""Run the API with the workspace mounted at /workspace: `uvicorn verita_workspace.main:app`.

Same configuration as the API (see verita_api.config), plus:
    VERITA_WORKSPACE_SECRET   required; signs workspace sessions (32+ random bytes, hex or base64)
    VERITA_APPROVAL_LIMITS    optional JSON {"maya@lender": 50000}: per-person approval limits
    VERITA_INSECURE_COOKIES   set to 1 only for local http development
    VERITA_OIDC_ISSUER        optional: turns on "Sign in with your company account", with
    VERITA_OIDC_CLIENT_ID / VERITA_OIDC_CLIENT_SECRET / VERITA_OIDC_REDIRECT_URI / VERITA_OIDC_TENANT
    VERITA_OIDC_ROLE_MAP      JSON {"idp-group": ["reviewer"], "idp-admins": ["reviewer", "admin"]}
    VERITA_KEY_LOGIN          set to 0 to allow SSO only
"""

from __future__ import annotations

import json
import os

from fastapi import FastAPI

from verita_api.app import create_app
from verita_api.config import build_settings

from .app import WorkspaceSettings, create_workspace_app


def _doc_store() -> object | None:
    dsn = os.environ.get("VERITA_DSN")
    if not dsn:
        return None
    from verita_ledger import PostgresDocStore

    return PostgresDocStore(dsn)


def _oidc() -> object | None:
    issuer = os.environ.get("VERITA_OIDC_ISSUER")
    if not issuer:
        return None
    from .oidc import OidcClient, OidcConfig

    role_map = {g: set(r) for g, r in json.loads(os.environ["VERITA_OIDC_ROLE_MAP"]).items()}
    return OidcClient(OidcConfig(issuer=issuer, client_id=os.environ["VERITA_OIDC_CLIENT_ID"],
                                 client_secret=os.environ["VERITA_OIDC_CLIENT_SECRET"],
                                 redirect_uri=os.environ["VERITA_OIDC_REDIRECT_URI"],
                                 tenant_id=os.environ["VERITA_OIDC_TENANT"], role_map=role_map))


def build_app() -> FastAPI:
    secret = os.environ.get("VERITA_WORKSPACE_SECRET", "")
    if len(secret) < 32:
        raise RuntimeError("VERITA_WORKSPACE_SECRET must be set to at least 32 characters")
    api = build_settings()
    app = create_app(api)
    app.mount("/workspace", create_workspace_app(WorkspaceSettings(
        gateway=api.gateway, evidence=api.evidence, api_keys=api.api_keys, secret_key=secret,
        approval_limits={k: float(v) for k, v in json.loads(os.environ.get("VERITA_APPROVAL_LIMITS", "{}")).items()},
        secure_cookies=os.environ.get("VERITA_INSECURE_COOKIES") != "1",
        proposal_store=_doc_store(), oidc=_oidc(),
        allow_key_login=os.environ.get("VERITA_KEY_LOGIN", "1") != "0",
    )))
    return app


app = build_app()
