"""A minimal OpenID Connect provider for tests and local development. Never use it in production.

Supports discovery, authorization code with PKCE (S256), the token endpoint with client_secret_post,
and a JWKS endpoint. `MockIdp.user` picks who "signs in" at /authorize.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import RedirectResponse


@dataclass
class MockIdp:
    issuer: str = "http://idp.test"
    client_id: str = "verita-workspace"
    client_secret: str = "idp-client-secret"
    redirect_uris: set[str] = field(default_factory=lambda: {"http://testserver/workspace/sso/callback"})
    users: dict[str, dict[str, Any]] = field(default_factory=lambda: {
        "maya": {"sub": "u-maya", "email": "maya@acme.example", "email_verified": True, "groups": ["verita-reviewers"]},
        "ravi": {"sub": "u-ravi", "email": "ravi@acme.example", "email_verified": True, "groups": ["verita-admins"]},
        "neha": {"sub": "u-neha", "email": "neha@acme.example", "email_verified": True, "groups": ["verita-admins"]},
        "omar": {"sub": "u-omar", "email": "omar@acme.example", "email_verified": True, "groups": ["finance"]},
    })
    user: str = "maya"
    key: rsa.RSAPrivateKey = field(default_factory=lambda: rsa.generate_private_key(public_exponent=65537,
                                                                                     key_size=2048))
    kid: str = "k1"
    codes: dict[str, dict[str, Any]] = field(default_factory=dict)
    overrides: dict[str, Any] = field(default_factory=dict)  # claim overrides, for negative tests

    def id_token(self, user: str, nonce: str, **extra: Any) -> str:
        now = int(time.time())
        claims = {"iss": self.issuer, "aud": self.client_id, "iat": now, "exp": now + 300, "nonce": nonce,
                  **self.users[user], **self.overrides, **extra}
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": self.kid})

    def jwks(self) -> dict[str, Any]:
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        return {"keys": [{**jwk, "kid": self.kid, "use": "sig", "alg": "RS256"}]}


def build_app(idp: MockIdp) -> FastAPI:
    app = FastAPI()

    @app.get("/.well-known/openid-configuration")
    def discovery() -> dict[str, Any]:
        return {"issuer": idp.issuer, "authorization_endpoint": f"{idp.issuer}/authorize",
                "token_endpoint": f"{idp.issuer}/token", "jwks_uri": f"{idp.issuer}/jwks",
                "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"],
                "id_token_signing_alg_values_supported": ["RS256"]}

    @app.get("/jwks")
    def jwks() -> dict[str, Any]:
        return idp.jwks()

    @app.get("/authorize")
    def authorize(client_id: str, redirect_uri: str, state: str, nonce: str, code_challenge: str,
                  code_challenge_method: str, response_type: str = "code", scope: str = "") -> RedirectResponse:
        if client_id != idp.client_id or redirect_uri not in idp.redirect_uris:
            raise HTTPException(400, "unknown client or redirect")
        if code_challenge_method != "S256" or response_type != "code":
            raise HTTPException(400, "unsupported")
        code = secrets.token_urlsafe(16)
        idp.codes[code] = {"user": idp.user, "nonce": nonce, "challenge": code_challenge,
                           "redirect_uri": redirect_uri, "exp": time.time() + 60}
        return RedirectResponse(f"{redirect_uri}?{urlencode({'code': code, 'state': state})}", status_code=302)

    @app.post("/token")
    def token(grant_type: str = Form(), code: str = Form(), redirect_uri: str = Form(), client_id: str = Form(),
              client_secret: str = Form(), code_verifier: str = Form()) -> dict[str, Any]:
        grant = idp.codes.pop(code, None)  # single use
        if grant is None or grant["exp"] < time.time() or grant_type != "authorization_code":
            raise HTTPException(400, "invalid_grant")
        if client_id != idp.client_id or not secrets.compare_digest(client_secret, idp.client_secret):
            raise HTTPException(401, "invalid_client")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).rstrip(b"=").decode()
        if challenge != grant["challenge"] or redirect_uri != grant["redirect_uri"]:
            raise HTTPException(400, "invalid_grant")
        return {"access_token": secrets.token_urlsafe(16), "token_type": "Bearer", "expires_in": 300,
                "id_token": idp.id_token(grant["user"], grant["nonce"])}

    return app
