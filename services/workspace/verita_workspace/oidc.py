"""OpenID Connect sign-in for the workspace (Okta, Azure AD / Entra ID, Google Workspace, Keycloak...).

Authorization code flow with PKCE (S256), `state` against login CSRF and `nonce` against token
replay. The ID token's signature is checked with the provider's published keys (JWKS), together
with issuer, audience, expiry and nonce. Roles come from a group claim mapped by the tenant:
someone in no mapped group cannot sign in.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt


class OidcError(Exception):
    pass


@dataclass
class OidcConfig:
    issuer: str
    client_id: str
    client_secret: str
    redirect_uri: str
    tenant_id: str
    role_map: dict[str, set[str]]  # IdP group -> workspace scopes, e.g. {"verita-admins": {"reviewer", "admin"}}
    groups_claim: str = "groups"
    scopes: str = "openid email profile"
    require_verified_email: bool = True
    allowed_algorithms: tuple[str, ...] = ("RS256", "ES256")
    leeway_s: int = 60


@dataclass
class LoginStart:
    url: str
    state: str
    nonce: str
    verifier: str


@dataclass
class Identity:
    principal: str
    scopes: frozenset[str]
    groups: list[str] = field(default_factory=list)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class OidcClient:
    def __init__(self, config: OidcConfig, http: httpx.Client | None = None) -> None:
        self.config = config
        self.http = http or httpx.Client(timeout=10)
        self._meta: dict[str, Any] | None = None
        self._jwks: tuple[float, dict[str, Any]] | None = None

    def metadata(self) -> dict[str, Any]:
        if self._meta is None:
            r = self.http.get(self.config.issuer.rstrip("/") + "/.well-known/openid-configuration")
            r.raise_for_status()
            meta = r.json()
            if meta.get("issuer") != self.config.issuer:
                raise OidcError("discovery document is for a different issuer")
            self._meta = meta
        return self._meta

    def start(self) -> LoginStart:
        meta = self.metadata()
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier, challenge = _pkce()
        params = {"response_type": "code", "client_id": self.config.client_id,
                  "redirect_uri": self.config.redirect_uri, "scope": self.config.scopes, "state": state,
                  "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256"}
        return LoginStart(f"{meta['authorization_endpoint']}?{urlencode(params)}", state, nonce, verifier)

    def _keys(self, force: bool = False) -> dict[str, Any]:
        if force or self._jwks is None or time.time() - self._jwks[0] > 3600:
            r = self.http.get(self.metadata()["jwks_uri"])
            r.raise_for_status()
            self._jwks = (time.time(), r.json())
        return self._jwks[1]

    def _signing_key(self, kid: str | None) -> Any:
        for attempt in (False, True):  # refetch once: the provider may have rotated keys
            for jwk in self._keys(force=attempt).get("keys", []):
                if kid is None or jwk.get("kid") == kid:
                    return jwt.PyJWK(jwk).key
        raise OidcError("no published key matches the token")

    def finish(self, code: str, *, verifier: str, nonce: str) -> Identity:
        meta = self.metadata()
        r = self.http.post(meta["token_endpoint"], data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.config.redirect_uri,
            "client_id": self.config.client_id, "client_secret": self.config.client_secret,
            "code_verifier": verifier})
        if r.status_code != 200:
            raise OidcError(f"token exchange failed ({r.status_code})")
        id_token = r.json().get("id_token")
        if not id_token:
            raise OidcError("no ID token in the response")
        try:
            header = jwt.get_unverified_header(id_token)
            if header.get("alg") not in self.config.allowed_algorithms:
                raise OidcError(f"token algorithm {header.get('alg')} is not allowed")
            claims = jwt.decode(id_token, self._signing_key(header.get("kid")),
                                algorithms=list(self.config.allowed_algorithms), audience=self.config.client_id,
                                issuer=self.config.issuer, leeway=self.config.leeway_s,
                                options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except jwt.PyJWTError as exc:
            raise OidcError(f"ID token rejected: {exc}") from exc
        if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
            raise OidcError("nonce mismatch")
        email = str(claims.get("email") or "")
        if self.config.require_verified_email and (not email or claims.get("email_verified") is not True):
            raise OidcError("the identity provider did not confirm this email address")
        groups = [str(g) for g in (claims.get(self.config.groups_claim) or [])]
        scopes: set[str] = set()
        for g in groups:
            scopes |= self.config.role_map.get(g, set())
        scopes &= {"reviewer", "admin"}  # the IdP can never grant agent or verifier scopes here
        if not scopes:
            raise OidcError("your account isn't in a group that can use the workspace")
        return Identity(email or str(claims["sub"]), frozenset(scopes), groups)
