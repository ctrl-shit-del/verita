"""OIDC sign-in: the happy path and the ways it must fail."""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from sandbox import TENANT
from sandbox.stack import Stack, build_stack
from verita_workspace.oidc_mock import build_app as build_idp

WS = "/workspace"


@pytest.fixture
def st() -> Stack:
    return build_stack(sso=True)


def begin(c: TestClient) -> tuple[str, str]:
    """Start sign-in; return (state, authorize URL) without following the provider."""
    r = c.get(f"{WS}/sso/start", follow_redirects=False)
    assert r.status_code == 303
    url = r.headers["location"]
    return parse_qs(urlparse(url).query)["state"][0], url


def authorize(st: Stack, url: str) -> str:
    """The browser visits the provider, which redirects back with a code."""
    r = TestClient(build_idp(st.idp)).get(url.replace(st.idp.issuer, ""), follow_redirects=False)
    assert r.status_code == 302, r.text
    return r.headers["location"]


def sign_in(st: Stack, user: str) -> tuple[TestClient, object]:
    st.idp.user = user
    c = TestClient(st.app)
    _, url = begin(c)
    back = authorize(st, url)
    r = c.get(back.replace("http://testserver", ""), follow_redirects=False)
    return c, r


def test_sso_sign_in_maps_groups_to_roles(st: Stack) -> None:
    c, r = sign_in(st, "ravi")
    assert r.status_code == 200 and 'http-equiv="refresh"' in r.text  # type: ignore[attr-defined]
    page = c.get(f"{WS}/queue").text
    assert "ravi@acme.example" in page and "admin" in page
    assert c.get(f"{WS}/controls").status_code == 200
    reviewer, _ = sign_in(st, "maya")
    assert reviewer.get(f"{WS}/controls").status_code == 403


def test_user_in_no_mapped_group_is_refused(st: Stack) -> None:
    c, r = sign_in(st, "omar")
    assert r.status_code == 403 and "in a group that can use the workspace" in r.text  # type: ignore[attr-defined]
    assert c.get(f"{WS}/queue", follow_redirects=False).status_code == 303


def test_state_mismatch_is_refused(st: Stack) -> None:
    c = TestClient(st.app)
    _, url = begin(c)
    back = authorize(st, url).replace("state=", "state=forged")
    assert c.get(back.replace("http://testserver", ""), follow_redirects=False).status_code == 403


def test_callback_without_the_browser_cookie_is_refused(st: Stack) -> None:
    c = TestClient(st.app)
    _, url = begin(c)
    back = authorize(st, url)
    attacker = TestClient(st.app)  # login CSRF: someone else's browser finishes the flow
    assert attacker.get(back.replace("http://testserver", ""), follow_redirects=False).status_code == 403


def test_code_cannot_be_replayed(st: Stack) -> None:
    c = TestClient(st.app)
    _, url = begin(c)
    back = authorize(st, url).replace("http://testserver", "")
    assert c.get(back, follow_redirects=False).status_code == 200
    _, url2 = begin(c)  # fresh cookie, old code
    old_code = parse_qs(urlparse(back).query)["code"][0]
    state2 = parse_qs(urlparse(url2).query)["state"][0]
    assert c.get(f"{WS}/sso/callback?code={old_code}&state={state2}", follow_redirects=False).status_code == 403


@pytest.mark.parametrize("override", [
    {"aud": "someone-else"},
    {"iss": "http://evil.test"},
    {"exp": int(time.time()) - 3600},
    {"email_verified": False},
    {"groups": ["verita-admins", "agent"], "nonce": "wrong"},
])
def test_bad_id_tokens_are_refused(st: Stack, override: dict[str, object]) -> None:
    st.idp.overrides = override
    _, r = sign_in(st, "ravi")
    assert r.status_code == 403  # type: ignore[attr-defined]


def test_token_signed_by_another_key_is_refused(st: Stack) -> None:
    good = st.idp.jwks()  # the published keys stay the old ones...
    st.idp.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    st.idp.jwks = lambda: good  # type: ignore[method-assign]  # ...while tokens are signed by a new key
    _, r = sign_in(st, "ravi")
    assert r.status_code == 403  # type: ignore[attr-defined]


def test_unsigned_token_is_refused(st: Stack) -> None:
    orig = st.idp.id_token

    def none_alg(user: str, nonce: str, **extra: object) -> str:
        claims = jwt.decode(orig(user, nonce), options={"verify_signature": False})
        return jwt.encode(claims, key=None, algorithm="none")  # type: ignore[arg-type]

    st.idp.id_token = none_alg  # type: ignore[method-assign]
    _, r = sign_in(st, "ravi")
    assert r.status_code == 403  # type: ignore[attr-defined]


def test_key_login_can_be_turned_off() -> None:
    st = build_stack(sso=True, key_login=False)
    r = TestClient(st.app).post(f"{WS}/login", data={"key": "adm-ravi-dev"}, follow_redirects=False)
    assert r.status_code == 403
    assert 'name="key"' not in TestClient(st.app).get(f"{WS}/login").text


def test_signing_in_makes_a_person_known_as_a_reviewer(st: Stack) -> None:
    book = st.world.gateway.approvers
    assert "ravi@acme.example" not in book.reviewers(TENANT)
    sign_in(st, "ravi")
    sign_in(st, "omar")  # refused, so not a reviewer
    assert "ravi@acme.example" in book.reviewers(TENANT) and not any("omar" in p for p in book.reviewers(TENANT))


def test_a_key_that_cannot_open_the_workspace_does_not_count_as_a_reviewer() -> None:
    assert "maya@acme" in build_stack(sso=True).world.gateway.approvers.reviewers(TENANT)
    assert build_stack(sso=True, key_login=False).world.gateway.approvers.reviewers(TENANT) == set()
