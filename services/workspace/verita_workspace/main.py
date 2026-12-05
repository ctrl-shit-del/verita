"""Run the API with the workspace mounted at /workspace: `uvicorn verita_workspace.main:app`.

Same configuration as the API (see verita_api.config), plus:
    VERITA_WORKSPACE_SECRET   required; signs workspace sessions (32+ random bytes, hex or base64)
    VERITA_APPROVAL_LIMITS    optional JSON {"maya@lender": 50000}: per-person approval limits
    VERITA_INSECURE_COOKIES   set to 1 only for local http development
"""

from __future__ import annotations

import json
import os

from fastapi import FastAPI

from verita_api.app import create_app
from verita_api.config import build_settings

from .app import WorkspaceSettings, create_workspace_app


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
    )))
    return app


app = build_app()
