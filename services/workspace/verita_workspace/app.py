"""The Verita workspace: where reviewers approve requests and risk teams change policy safely.

Server-rendered (no build step), so it runs anywhere the API runs. Sign-in uses the same scoped
API keys as the API (SSO comes later): `reviewer` keys see the queue and decide requests;
`admin` keys also propose and publish policy changes and use the kill switch.

Security properties:
- Sessions are signed, HttpOnly, SameSite=Strict cookies that expire; every form carries a CSRF token.
- Every approval or rejection needs a reason code; "other" also needs a note.
- Approval limits are checked by the gateway; pages only explain why a button is missing.
- Policy changes are replayed against real past decisions before anyone can publish them, and
  the person who proposed a change cannot publish it. The gateway enforces that rule again.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import Cookie, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeTimedSerializer
from jinja2 import Environment, FileSystemLoader, select_autoescape

from verita_api.app import ApiKey, hash_key
from verita_gateway import (
    DecisionRequest,
    Gateway,
    GatewayError,
    InvalidTransition,
    NotFound,
    PolicyError,
    RequestState,
    verify_chain,
)
from verita_gateway.approvers import person
from verita_gateway.evidence import EvidenceStore

from .brief import EVENT_LABEL, STATE_LABEL, build_brief, fmt
from .proposals import ProposalBook, ProposalError, compile_candidate, run_replay

HERE = Path(__file__).parent
log = logging.getLogger("verita.workspace")
COOKIE = "verita_ws"
OIDC_COOKIE = "verita_ws_oidc"

APPROVE_CODES = {
    "verified_records": "Checked against the customer's records",
    "duplicate_confirmed": "Duplicate or failed debit confirmed",
    "goodwill": "Within goodwill guidelines",
    "documents_checked": "Supporting documents checked",
    "other": "Other (explain in the note)",
}
RECONCILE_CODES = {
    "provider_dashboard": "Checked in the provider's dashboard",
    "provider_support": "Confirmed by the provider's support",
    "statement": "Checked against a statement or settlement file",
    "other": "Other (explain in the note)",
}
REJECT_CODES = {
    "not_eligible": "Not eligible under policy",
    "suspected_fraud": "Suspected fraud or account takeover",
    "needs_documents": "Needs documents from the customer",
    "duplicate_request": "Duplicate of another request",
    "other": "Other (explain in the note)",
}
FLASH = {
    "approved": "Approved. The action ran and the customer has been told.",
    "approved_nohook": "Approved. The agent will finish the action.",
    "rejected": "Rejected. The customer has been told the team will follow up.",
    "notice_queued": "The message will be sent again shortly.",
    "portal_held": "Sent for approval. Someone else has to confirm it before the portal is told.",
    "portal_read": "The dispute portal was read.",
    "portal_down": "The dispute portal didn't answer. Try again shortly.",
    "reconciled": "Outcome recorded. The case and the customer have been updated.",
    "reconciled_nohook": "Outcome recorded. Nobody was told automatically, so follow up with the customer.",
    "reconcile_second": "Recorded. A second person has to confirm that it didn't happen.",
    "proposed": "Proposal saved with its replay report. A second admin must publish it.",
    "published": "Published. New decisions use this version from now on.",
    "withdrawn": "Proposal withdrawn.",
    "limit_proposed": "Change proposed. A second admin must publish it.",
    "limit_published": "Published. It applies from now on.",
    "kill_on": "Kill switch on. Matching actions now escalate to the team.",
    "kill_off": "Kill switch off.",
    "sent": "Reply sent to the customer.",
    "case_submitted": "Sent to the policy gateway.",
    "case_decided": "Decision recorded. It counts as a shadow-mode sample.",
    "autonomy_proposed": "Autonomy proposal saved with its replay. A second admin must publish it.",
    "audit_agreed": "Review saved.",
    "audit_disagreed": "Review saved. If it raised an alarm, the Autonomy page shows it.",
    "held": "Part of this reply isn't backed by a record or article, so a second person must approve it.",
}

Session = Annotated[str | None, Cookie(alias=COOKIE)]  # module level: FastAPI resolves annotations here
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cache-Control": "no-store",
}
ReconcileHook = Callable[[str, str, bool], bool]  # (tenant, request_id, happened) -> handled
ReviewHook = Callable[[str, str, bool, str | None], bool]  # (tenant, request_id, approved, token) -> handled


@dataclass
class WorkspaceSettings:
    gateway: Gateway
    evidence: EvidenceStore
    api_keys: dict[str, ApiKey]
    secret_key: str
    on_review: ReviewHook | None = None
    on_reconciled: ReconcileHook | None = None  # a person recorded what happened to an unclear request
    segment_by: dict[str, list[str]] = field(default_factory=dict)  # action -> context paths for replay segments
    proposal_store: Any = None  # DocStore; in-memory when None, PostgresDocStore in production
    copilot: Any = None  # verita_agent.Copilot; the copilot pages are hidden when None
    oidc: Any = None  # verita_workspace.oidc.OidcClient: "Sign in with SSO"
    allow_key_login: bool = True  # turn off once SSO is set up
    disputes: Any = None  # verita_disputes.DisputeService: the Cases and Autonomy pages
    autonomy_thresholds: Any = None  # verita_disputes.autonomy.Thresholds
    session_seconds: int = 8 * 3600
    secure_cookies: bool = True


@dataclass(frozen=True)
class User:
    tenant_id: str
    principal: str
    scopes: frozenset[str]
    csrf: str

    @property
    def admin(self) -> bool:
        return "admin" in self.scopes


class _Redirect(Exception):  # control flow, not an error
    def __init__(self, to: str) -> None:
        self.to = to


def create_workspace_app(settings: WorkspaceSettings) -> FastAPI:
    if settings.allow_key_login:  # otherwise a key can't open this workspace, so its holder can't confirm anything
        for k in settings.api_keys.values():
            if {"reviewer", "admin"} & k.scopes:
                settings.gateway.approvers.know(k.tenant_id, k.principal)
    app = FastAPI(title="Verita workspace", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape(["html"]))
    env.filters["fmt"] = fmt
    env.globals["has_copilot"] = settings.copilot is not None
    env.globals["has_sso"] = settings.oidc is not None
    env.globals["has_disputes"] = settings.disputes is not None
    env.globals["key_login"] = settings.allow_key_login
    oidc_signer = URLSafeTimedSerializer(settings.secret_key, salt="verita-workspace-oidc")
    signer = URLSafeTimedSerializer(settings.secret_key, salt="verita-workspace")
    book = ProposalBook(settings.gateway, settings.evidence, settings.proposal_store)
    app.state.proposals = book
    if settings.disputes is not None:
        def propose_withdrawal(tenant_id: str, action: str, text: str, note: str, person: str) -> str:
            # The reviewer who raised the alarm counts as the proposer, so publishing still takes a second person.
            return book.propose_once(tenant_id, action, text, proposer=person, note=note,
                                     segment_by=["case.band"]).id

        settings.disputes.audit.propose_withdrawal = propose_withdrawal
    gw = settings.gateway

    @app.exception_handler(_Redirect)
    async def _redirect(request: Request, exc: _Redirect) -> Response:
        return RedirectResponse(base(request) + exc.to, status_code=303)

    def base(request: Request) -> str:
        return str(request.scope.get("root_path", "")).rstrip("/")

    def render(request: Request, name: str, user: User | None, status: int = 200, **ctx: Any) -> HTMLResponse:
        flash = FLASH.get(request.query_params.get("done", ""))
        html = env.get_template(name).render(base=base(request), user=user, flash=flash, state_label=STATE_LABEL,
                                             **ctx)
        return HTMLResponse(html, status_code=status, headers=SECURITY_HEADERS)

    def current(session: str | None, *, admin: bool = False) -> User:
        if not session:
            raise _Redirect("/login")
        try:
            data = signer.loads(session, max_age=settings.session_seconds)
        except BadSignature as exc:
            raise _Redirect("/login") from exc
        user = User(data["t"], data["p"], frozenset(data["s"]), data["c"])
        if admin and not user.admin:
            raise HTTPException(403, "This needs an admin key.")
        return user

    def check_csrf(user: User, token: str) -> None:
        if not hmac.compare_digest(user.csrf, token or ""):
            raise HTTPException(403, "The form expired. Reload the page and try again.")

    # ---- sign in ------------------------------------------------------------------
    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> HTMLResponse:
        return render(request, "login.html", None)

    def start_session(request: Request, resp: Response, tenant_id: str, principal: str, scopes: Any,
                      method: str) -> Response:
        token = signer.dumps({"t": tenant_id, "p": principal, "s": sorted(set(scopes) & {"reviewer", "admin"}),
                              "c": secrets.token_urlsafe(24), "m": method})
        resp.set_cookie(COOKIE, token, max_age=settings.session_seconds, httponly=True, samesite="strict",
                        secure=settings.secure_cookies, path=base(request) or "/")
        return resp

    @app.post("/login")
    def login(request: Request, key: Annotated[str, Form()]) -> Response:
        if not settings.allow_key_login:
            return render(request, "login.html", None, 403, error="Sign in with your company account.")
        found = settings.api_keys.get(hash_key(key.strip()))
        if found is None or not ({"reviewer", "admin"} & found.scopes):
            return render(request, "login.html", None, 401, error="That key can't open the workspace.")
        resp = RedirectResponse(base(request) + "/queue", status_code=303)
        return start_session(request, resp, found.tenant_id, found.principal, found.scopes, "key")

    @app.get("/sso/start")
    def sso_start(request: Request) -> Response:
        if settings.oidc is None:
            raise HTTPException(404)
        try:
            start = settings.oidc.start()
        except Exception as exc:
            return render(request, "login.html", None, 502, error=f"Couldn't reach the sign-in provider: {exc}")
        resp = RedirectResponse(start.url, status_code=303)
        # SameSite=Lax (not Strict): the provider sends the browser back with a cross-site redirect.
        resp.set_cookie(OIDC_COOKIE, oidc_signer.dumps({"s": start.state, "n": start.nonce, "v": start.verifier}),
                        max_age=600, httponly=True, samesite="lax", secure=settings.secure_cookies,
                        path=(base(request) or "") + "/sso")
        return resp

    @app.get("/sso/callback")
    def sso_callback(request: Request, code: str = "", state: str = "", error: str = "",
                     pending: Annotated[str | None, Cookie(alias=OIDC_COOKIE)] = None) -> Response:
        if settings.oidc is None:
            raise HTTPException(404)
        from .oidc import OidcError

        try:
            if error:
                raise OidcError(f"the provider returned an error: {error}")
            if not pending:
                raise OidcError("sign-in expired; start again")
            data = oidc_signer.loads(pending, max_age=600)
            if not code or not secrets.compare_digest(str(data["s"]), state):
                raise OidcError("sign-in state doesn't match; start again")
            ident = settings.oidc.finish(code, verifier=data["v"], nonce=data["n"])
        except (OidcError, BadSignature) as exc:
            resp = render(request, "login.html", None, 403, error=str(exc))
            resp.delete_cookie(OIDC_COOKIE, path=(base(request) or "") + "/sso")
            return resp
        # A same-site hop: the Strict session cookie isn't sent on the provider's cross-site redirect chain.
        target = base(request) + "/queue"
        resp = HTMLResponse(f'<!doctype html><meta http-equiv="refresh" content="0;url={target}">'
                            f'<a href="{target}">Continue</a>', headers=SECURITY_HEADERS)
        resp.delete_cookie(OIDC_COOKIE, path=(base(request) or "") + "/sso")
        gw.approvers.signed_in(settings.oidc.config.tenant_id, ident.principal)
        return start_session(request, resp, settings.oidc.config.tenant_id, ident.principal, ident.scopes, "sso")

    @app.post("/logout")
    def logout(request: Request, session: Session = None, csrf: Annotated[str, Form()] = "") -> Response:
        check_csrf(current(session), csrf)
        resp = RedirectResponse(base(request) + "/login", status_code=303)
        resp.delete_cookie(COOKIE, path=base(request) or "/")
        return resp

    @app.get("/")
    def home(request: Request) -> Response:
        return RedirectResponse(base(request) + "/queue", status_code=303)

    # ---- queue and requests ---------------------------------------------------------
    @app.get("/queue", response_class=HTMLResponse)
    def queue(request: Request, session: Session = None) -> HTMLResponse:
        user = current(session)
        gw.recover_stalled(user.tenant_id)  # attempts whose server died show up below instead of staying "running"
        unknown = gw.list_requests(user.tenant_id, {RequestState.NEEDS_RECONCILIATION})
        unknown.sort(key=lambda r: r.connector_called_at or r.updated_at)
        waiting = gw.list_requests(user.tenant_id, {RequestState.AWAITING_APPROVAL})
        waiting.sort(key=lambda r: r.decision.created_at)  # oldest first: they have waited longest
        escalated = gw.list_requests(user.tenant_id, {RequestState.ESCALATED}, limit=50)
        recent = gw.list_requests(user.tenant_id, limit=25)
        rows = [build_brief(r, gw.policy(user.tenant_id, r.request.action), [], {}, []) for r in waiting]
        return render(request, "queue.html", user, waiting=rows,
                      unknown=[build_brief(r, gw.policy(user.tenant_id, r.request.action), [], {}, [])
                               for r in unknown],
                      escalated=[build_brief(r, None, [], {}, []) for r in escalated],
                      recent=[build_brief(r, None, [], {}, []) for r in recent],
                      killed=sorted(gw.killed(user.tenant_id)))

    def brief_for(user: User, request_id: str) -> Any:
        try:
            rec = gw.get(user.tenant_id, request_id)
        except NotFound as exc:
            raise HTTPException(404, "No such request.") from exc
        related = [r for r in gw.list_requests(user.tenant_id, limit=500) if r.request.subject == rec.request.subject]
        return rec, build_brief(rec, gw.policy(user.tenant_id, rec.request.action),
                                settings.evidence.records(user.tenant_id), settings.evidence.payloads(user.tenant_id),
                                related)

    def over_limit(user: User, request_id: str) -> str | None:
        """What the page says instead of offering the button. The gateway refuses the approval either way."""
        return gw.approval_problem(user.tenant_id, request_id, user.principal)

    @app.get("/requests/{request_id}", response_class=HTMLResponse)
    def request_detail(request: Request, request_id: str, session: Session = None) -> HTMLResponse:
        user = current(session)
        _, brief = brief_for(user, request_id)
        if brief.can_reconcile:
            return reconcile_page(request, user, request_id)
        return render(request, "request.html", user, b=brief, approve_codes=APPROVE_CODES, reject_codes=REJECT_CODES,
                      over_limit=over_limit(user, request_id))

    def reconcile_page(request: Request, user: User, request_id: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        rec, brief = brief_for(user, request_id)
        return render(request, "request.html", user, status, b=brief, approve_codes=APPROVE_CODES,
                      reject_codes=REJECT_CODES, reconcile_codes=RECONCILE_CODES,
                      second=gw.needs_second_reviewer(user.tenant_id, request_id),
                      first_by=rec.reconcile_first_by,
                      can_break_glass=gw.break_glass_problem(user.tenant_id, request_id, user.principal) is None,
                      over_limit=over_limit(user, request_id), **ctx)

    @app.post("/requests/{request_id}/check", response_class=HTMLResponse)
    def check(request: Request, request_id: str, session: Session = None,
              csrf: Annotated[str, Form()] = "") -> HTMLResponse:
        user = current(session)
        check_csrf(user, csrf)
        brief_for(user, request_id)  # 404 when it isn't this tenant's
        found = gw.check_provider(user.tenant_id, request_id, by=user.principal)
        return reconcile_page(request, user, request_id, checked=True, check=found)

    @app.post("/requests/{request_id}/confirm-reversal", response_class=HTMLResponse)
    def confirm_reversal(request: Request, request_id: str, session: Session = None,
                         csrf: Annotated[str, Form()] = "") -> HTMLResponse:
        """Did something that ran fail afterwards? Only the provider's own answer counts."""
        user = current(session)
        check_csrf(user, csrf)
        brief_for(user, request_id)
        try:
            changed = gw.confirm_reversal(user.tenant_id, request_id)
            said = ("The provider says it failed afterwards." if changed
                    else "The provider doesn't report a failure, or can't be asked from here.")
        except InvalidTransition as exc:
            said = str(exc)
        except Exception as exc:
            log.warning("provider lookup failed: %s", type(exc).__name__)
            said = "The provider didn't answer. Try again shortly."
        _, brief = brief_for(user, request_id)
        if brief.can_reconcile:
            return reconcile_page(request, user, request_id)
        return render(request, "request.html", user, b=brief, provider_said=said)

    @app.post("/requests/{request_id}/reconcile")
    def reconcile(request: Request, request_id: str, session: Session = None, csrf: Annotated[str, Form()] = "",
                  outcome: Annotated[str, Form()] = "", reference: Annotated[str, Form()] = "",
                  code: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "",
                  break_glass: Annotated[str, Form()] = "") -> Response:
        user = current(session)
        check_csrf(user, csrf)
        rec, _ = brief_for(user, request_id)
        try:
            if outcome not in {"happened", "did_not_happen"}:
                raise ValueError("Say whether it happened.")
            happened = outcome == "happened"
            closed = gw.reconcile(user.tenant_id, request_id, happened=happened, reviewer=user.principal,
                                  reason=reason_from(RECONCILE_CODES, code, note), reference=reference,
                                  break_glass=break_glass == "1")
        except (ValueError, GatewayError) as exc:
            return reconcile_page(request, user, request_id, 400, error=str(exc))
        if closed.state is RequestState.NEEDS_RECONCILIATION:
            raise _Redirect(f"/requests/{request_id}?done=reconcile_second")
        try:
            if settings.disputes is not None and rec.request.channel == "disputes":
                handled = settings.disputes.after_reconcile(request_id, happened=happened, by=user.principal)
            else:
                handled = bool(settings.on_reconciled and settings.on_reconciled(user.tenant_id, request_id, happened))
        except Exception as exc:  # the outcome is recorded either way; a person has to do the rest
            log.warning("reconcile follow-up failed: %s", type(exc).__name__)
            handled = False
        raise _Redirect(f"/requests/{request_id}?done={'reconciled' if handled else 'reconciled_nohook'}")

    def reason_from(codes: dict[str, str], code: str, note: str) -> str:
        if code not in codes:
            raise ValueError("Pick a reason code.")
        if code == "other" and not note.strip():
            raise ValueError("Add a note when the reason is 'Other'.")
        return f"{code}: {codes[code]}" + (f" — {note.strip()}" if note.strip() else "")

    @app.post("/requests/{request_id}/approve")
    def approve(request: Request, request_id: str, session: Session = None, csrf: Annotated[str, Form()] = "",
                code: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "") -> Response:
        user = current(session)
        check_csrf(user, csrf)
        rec, brief = brief_for(user, request_id)
        error = None
        try:
            reason = reason_from(APPROVE_CODES, code, note)
            token = gw.approve(user.tenant_id, request_id, approver=user.principal, reason=reason)
        except (ValueError, GatewayError) as exc:
            error = str(exc)
        if error:
            return render(request, "request.html", user, 400, b=brief, approve_codes=APPROVE_CODES,
                          reject_codes=REJECT_CODES, over_limit=over_limit(user, request_id),
                          error=error)
        if settings.disputes is not None and rec.request.channel == "disputes":
            handled = settings.disputes.after_review(request_id, approved=True, token=token, by=user.principal,
                                                     reason=reason)
        else:
            handled = settings.on_review(user.tenant_id, request_id, True, token) if settings.on_review else False
        if not handled and rec.request.channel == "workspace":  # replies written in the workspace run right here
            result = gw.execute(user.tenant_id, request_id, token=token, idempotency_key=request_id)
            handled = result.ok
        raise _Redirect(f"/requests/{request_id}?done={'approved' if handled else 'approved_nohook'}")

    @app.post("/requests/{request_id}/reject")
    def reject(request: Request, request_id: str, session: Session = None, csrf: Annotated[str, Form()] = "",
               code: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "") -> Response:
        user = current(session)
        check_csrf(user, csrf)
        rec, brief = brief_for(user, request_id)
        try:
            gw.reject(user.tenant_id, request_id, approver=user.principal, reason=reason_from(REJECT_CODES, code, note))
        except (ValueError, GatewayError) as exc:
            return render(request, "request.html", user, 400, b=brief, approve_codes=APPROVE_CODES,
                          reject_codes=REJECT_CODES, over_limit=over_limit(user, request_id),
                          error=str(exc))
        if settings.disputes is not None and rec.request.channel == "disputes":
            settings.disputes.after_review(request_id, approved=False, token=None, by=user.principal, reason=code)
        elif settings.on_review:
            settings.on_review(user.tenant_id, request_id, False, None)
        raise _Redirect(f"/requests/{request_id}?done=rejected")

    # ---- policies -----------------------------------------------------------------
    @app.get("/policies", response_class=HTMLResponse)
    def policies(request: Request, session: Session = None) -> HTMLResponse:
        user = current(session)
        return render(request, "policies.html", user, policies=gw.policies(user.tenant_id),
                      proposals=book.for_tenant(user.tenant_id), killed=gw.killed(user.tenant_id))

    def sandbox_page(request: Request, user: User, action: str, text: str, status: int = 200,
                     **ctx: Any) -> HTMLResponse:
        active = gw.policy(user.tenant_id, action)
        if active is None:
            raise HTTPException(404, "No active policy for that action.")
        return render(request, "sandbox.html", user, status, action=action, active=active, text=text,
                      segment=", ".join(settings.segment_by.get(action, [])), **ctx)

    @app.get("/policies/{action}/sandbox", response_class=HTMLResponse)
    def sandbox(request: Request, action: str, session: Session = None) -> HTMLResponse:
        user = current(session, admin=True)
        active = gw.policy(user.tenant_id, action)
        return sandbox_page(request, user, action, active.source if active else "")

    @app.post("/policies/{action}/sandbox")
    def sandbox_run(request: Request, action: str, session: Session = None, csrf: Annotated[str, Form()] = "",
                    text: Annotated[str, Form()] = "", intent: Annotated[str, Form()] = "replay",
                    note: Annotated[str, Form()] = "", segment: Annotated[str, Form()] = "") -> Response:
        user = current(session, admin=True)
        check_csrf(user, csrf)
        seg = [s.strip() for s in segment.split(",") if s.strip()][:4]
        try:
            if intent == "propose":
                p = book.propose(user.tenant_id, action, text, proposer=user.principal, note=note, segment_by=seg)
                raise _Redirect(f"/proposals/{p.id}?done=proposed")
            candidate = compile_candidate(text, action)
            view = run_replay(gw, settings.evidence, user.tenant_id, candidate, seg)
            return sandbox_page(request, user, action, text, report=view, candidate=candidate, note=note)
        except (PolicyError, ProposalError) as exc:
            return sandbox_page(request, user, action, text, 400, error=str(exc), note=note)

    @app.get("/proposals/{proposal_id}", response_class=HTMLResponse)
    def proposal(request: Request, proposal_id: str, session: Session = None) -> HTMLResponse:
        user = current(session)
        try:
            p = book.get(user.tenant_id, proposal_id)
        except ProposalError as exc:
            raise HTTPException(404, str(exc)) from exc
        active = gw.policy(user.tenant_id, p.action)
        return render(request, "proposal.html", user, p=p, active=active)

    @app.post("/proposals/{proposal_id}/{verb}")
    def proposal_decide(request: Request, proposal_id: str, verb: str, session: Session = None,
                        csrf: Annotated[str, Form()] = "", reason: Annotated[str, Form()] = "") -> Response:
        user = current(session, admin=True)
        check_csrf(user, csrf)
        try:
            if not reason.strip():
                raise ProposalError("Give a reason.")
            if verb == "publish":
                book.publish(user.tenant_id, proposal_id, approver=user.principal, reason=reason)
            elif verb == "withdraw":
                book.withdraw(user.tenant_id, proposal_id, by=user.principal, reason=reason)
            else:
                raise HTTPException(404)
        except (ProposalError, GatewayError, PolicyError) as exc:
            p = book.get(user.tenant_id, proposal_id)
            return render(request, "proposal.html", user, 400, p=p, active=gw.policy(user.tenant_id, p.action),
                          error=str(exc))
        raise _Redirect(f"/proposals/{proposal_id}?done={'published' if verb == 'publish' else 'withdrawn'}")

    # ---- copilot ---------------------------------------------------------------------
    def copilot() -> Any:
        if settings.copilot is None:
            raise HTTPException(404, "The copilot isn't configured for this workspace.")
        return settings.copilot

    @app.get("/copilot", response_class=HTMLResponse)
    def copilot_search(request: Request, session: Session = None, q: str = "") -> HTMLResponse:
        user = current(session)
        groups = copilot().search(q[:200]) if q.strip() else {}
        return render(request, "copilot.html", user, q=q, groups=groups)

    def customer_page(request: Request, user: User, customer_id: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        try:
            view = copilot().customer(customer_id)
        except KeyError as exc:
            raise HTTPException(404, "No such customer.") from exc
        ticket_id = ctx.pop("ticket_id", None) or request.query_params.get("ticket", "")
        ticket = next((t for t in view["tickets"] if t.id == ticket_id), None)
        if ticket is None and view["tickets"]:
            ticket = view["tickets"][0]
        question = ctx.pop("question", None)
        if question is None:
            question = ticket.description.split("\n")[0][:600] if ticket else ""
        return render(request, "customer.html", user, status, c=view, ticket=ticket, question=question, **ctx)

    @app.get("/copilot/customers/{customer_id}", response_class=HTMLResponse)
    def customer(request: Request, customer_id: str, session: Session = None) -> HTMLResponse:
        return customer_page(request, current(session), customer_id)

    @app.post("/copilot/customers/{customer_id}/draft", response_class=HTMLResponse)
    def draft(request: Request, customer_id: str, session: Session = None, csrf: Annotated[str, Form()] = "",
              ticket_id: Annotated[str, Form()] = "", question: Annotated[str, Form()] = "") -> HTMLResponse:
        user = current(session)
        check_csrf(user, csrf)
        d = copilot().draft(customer_id, question[:2000])
        return customer_page(request, user, customer_id, ticket_id=ticket_id, question=question, draft=d)

    @app.post("/copilot/customers/{customer_id}/send")
    def send(request: Request, customer_id: str, session: Session = None, csrf: Annotated[str, Form()] = "",
             ticket_id: Annotated[str, Form()] = "", question: Annotated[str, Form()] = "",
             body: Annotated[str, Form()] = "") -> Response:
        user = current(session)
        check_csrf(user, csrf)
        cp = copilot()
        view = cp.customer(customer_id)
        owned = any(t.id == ticket_id for t in view["tickets"])
        if not body.strip() or not ticket_id:
            return customer_page(request, user, customer_id, 400, ticket_id=ticket_id, question=question,
                                 error="Pick a ticket and write a reply.")
        check = cp.check_reply(customer_id, question, body)
        context = {**check.facts(), "ticket": {"owned_by_customer": owned}}
        if check.unsupported:
            context["draft"]["flagged"] = " | ".join(u["sentence"] for u in check.unsupported)[:1000]
        out = gw.decide(DecisionRequest(tenant_id=user.tenant_id, action="reply_to_customer",
                                        args={"ticket_id": ticket_id, "body": body.strip()}, context=context,
                                        channel="workspace", subject=customer_id, requested_by=user.principal))
        if out.token:
            result = gw.execute(user.tenant_id, out.decision.request_id, token=out.token,
                                idempotency_key=out.decision.request_id)
            if result.ok:
                raise _Redirect(f"/copilot/customers/{customer_id}?ticket={ticket_id}&done=sent")
            return customer_page(request, user, customer_id, 502, ticket_id=ticket_id, question=question,
                                 error=f"The helpdesk didn't accept the reply: {result.error}")
        if out.state is RequestState.AWAITING_APPROVAL:
            raise _Redirect(f"/requests/{out.decision.request_id}?done=held")
        return customer_page(request, user, customer_id, 400, ticket_id=ticket_id, question=question,
                             error=out.decision.rationale, unsupported=check.unsupported)

    # ---- dispute cases -------------------------------------------------------------------
    def disputes(user: User | None = None) -> Any:
        if settings.disputes is None:
            raise HTTPException(404, "Dispute operations aren't configured for this workspace.")
        if user is not None and user.tenant_id != settings.disputes.tenant_id:
            raise HTTPException(404, "Dispute operations aren't configured for your organisation.")
        return settings.disputes

    @app.get("/cases", response_class=HTMLResponse)
    def cases(request: Request, session: Session = None, show: str = "open") -> HTMLResponse:
        user = current(session)
        svc = disputes(user)
        everything = svc.store.cases(user.tenant_id)
        done = {"resolved", "rejected"}
        rows = [c for c in everything if (c.status.value in done) == (show == "closed")]
        rows.sort(key=lambda c: (c.deadline.days_left if c.deadline else 99, c.created_at))
        open_ = [c for c in everything if c.status.value not in done]
        stats = {"open": len(open_),
                 "due_today": sum(1 for c in open_ if c.deadline and c.deadline.days_left == 0),
                 "late": sum(1 for c in open_ if c.deadline and c.deadline.days_late > 0),
                 "accruing": sum(c.deadline.compensation_due for c in open_ if c.deadline and c.deadline.ours),
                 "pass_through": sum(1 for c in everything if c.pass_through and c.pass_through.breached),
                 "waiting": sum(1 for c in open_ if c.status.value == "awaiting_decision")}
        return render(request, "cases.html", user, rows=rows, stats=stats, show=show,
                      unreadable=svc.sources.quarantined, portal=svc.portal is not None)

    def case_page(request: Request, user: User, case_id: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        from verita_disputes import Action, DisputeError

        try:
            case = disputes(user).get(case_id)
        except DisputeError as exc:
            raise HTTPException(404, "No such case.") from exc
        req = gw.get(user.tenant_id, case.request_id) if case.request_id else None
        alternatives = [a for a in Action if case.recommendation and a is not case.recommendation.action
                        and a.value != "wait_for_data"]
        return render(request, "case.html", user, status, c=case, req=req, alternatives=alternatives,
                      ist=ZoneInfo("Asia/Kolkata"),
                      notices=disputes(user).notices.for_case(case_id) if disputes(user).notices else [],
                      over_limit=over_limit(user, case.request_id) if case.request_id else None, **ctx)

    @app.get("/cases/{case_id}", response_class=HTMLResponse)
    def case(request: Request, case_id: str, session: Session = None) -> HTMLResponse:
        return case_page(request, current(session), case_id)

    @app.post("/cases/{case_id}/submit")
    def case_submit(request: Request, case_id: str, session: Session = None,
                    csrf: Annotated[str, Form()] = "") -> Response:
        user = current(session)
        check_csrf(user, csrf)
        disputes(user).submit(case_id)
        raise _Redirect(f"/cases/{case_id}?done=case_submitted")

    @app.post("/cases/{case_id}/decide")
    def case_decide(request: Request, case_id: str, session: Session = None, csrf: Annotated[str, Form()] = "",
                    verdict: Annotated[str, Form()] = "", alternative: Annotated[str, Form()] = "",
                    reason: Annotated[str, Form()] = "") -> Response:
        from verita_disputes import Action, DisputeError

        user = current(session)
        check_csrf(user, csrf)
        try:
            alt = Action(alternative) if alternative else None
            disputes(user).decide(case_id, by=user.principal, accept=verdict == "accept", alternative=alt,
                                  reason=reason)
        except (DisputeError, GatewayError, ValueError) as exc:
            return case_page(request, user, case_id, 400, error=str(exc))
        raise _Redirect(f"/cases/{case_id}?done=case_decided")

    @app.post("/portal/poll")
    def portal_poll(session: Session = None, csrf: Annotated[str, Form()] = "") -> Response:
        user = current(session)
        check_csrf(user, csrf)
        try:
            disputes(user).poll_portal()
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("portal poll failed: %s", type(exc).__name__)
            raise _Redirect("/cases?done=portal_down") from exc
        raise _Redirect("/cases?done=portal_read")

    @app.post("/cases/{case_id}/send-again")
    def case_send_again(request: Request, case_id: str, session: Session = None, csrf: Annotated[str, Form()] = "",
                        notice: Annotated[str, Form()] = "") -> Response:
        user = current(session)
        check_csrf(user, csrf)
        notices = disputes(user).notices
        if notices is None or not notices.send_again(case_id, notice, by=user.principal):
            return case_page(request, user, case_id, 400, error="That message can't be sent again.")
        raise _Redirect(f"/cases/{case_id}?done=notice_queued")

    @app.post("/cases/{case_id}/portal")
    def case_portal(request: Request, case_id: str, session: Session = None, csrf: Annotated[str, Form()] = "",
                    step: Annotated[str, Form()] = "", reference: Annotated[str, Form()] = "",
                    text: Annotated[str, Form()] = "") -> Response:
        """Check a complaint on the dispute portal, or ask to answer or withdraw it."""
        from verita_disputes import DisputeError

        user = current(session)
        check_csrf(user, csrf)
        svc = disputes(user)
        if step == "check":
            try:
                svc.check_portal(case_id)
            except DisputeError as exc:
                raise HTTPException(404, "No such case.") from exc
            except Exception as exc:
                log.warning("portal check failed: %s", type(exc).__name__)
                return case_page(request, user, case_id, 502, error="The portal didn't answer. Try again shortly.")
            raise _Redirect(f"/cases/{case_id}?done=portal_read")
        if step not in {"respond", "close"}:
            return case_page(request, user, case_id, 400, error="Pick what to do on the portal.")
        try:
            rid = svc.answer_portal(case_id, reference, text=text, by=user.principal, close=step == "close")
        except (DisputeError, GatewayError, ValueError) as exc:
            return case_page(request, user, case_id, 400, error=str(exc))
        raise _Redirect(f"/requests/{rid}?done=portal_held")

    @app.get("/cases/{case_id}/evidence.{fmt_}")
    def case_evidence(request: Request, case_id: str, fmt_: str, session: Session = None) -> Response:
        import json as _json

        from verita_disputes import DisputeError
        from verita_disputes.evidence import build_pack, pack_pdf

        user = current(session)
        try:
            pack = build_pack(disputes(user).get(case_id), gw, settings.evidence)
        except DisputeError as exc:
            raise HTTPException(404, "No such case.") from exc
        if fmt_ == "json":
            return Response(_json.dumps(pack, indent=2, default=str), media_type="application/json",
                            headers={"Content-Disposition": f'attachment; filename="{case_id}-evidence.json"'})
        if fmt_ == "pdf":
            return Response(pack_pdf(pack), media_type="application/pdf",
                            headers={"Content-Disposition": f'attachment; filename="{case_id}-evidence.pdf"'})
        raise HTTPException(404)

    # ---- earned autonomy -----------------------------------------------------------------
    def thresholds() -> Any:
        from verita_disputes.autonomy import Thresholds

        return settings.autonomy_thresholds or Thresholds()

    def shadow_slices(user: User) -> list[Any]:
        from verita_disputes.autonomy import slices, still_counts

        store = disputes(user).store
        return slices(still_counts(store.shadow(user.tenant_id), store.audits(user.tenant_id)))

    def autonomy_page(request: Request, user: User, status: int = 200, **ctx: Any) -> HTMLResponse:
        from verita_disputes.autonomy import EARNED_PREFIXES

        t, audit = thresholds(), disputes(user).audit
        rows = [(s, *s.verdict(t)) for s in shadow_slices(user)]
        earned = [(p.action.name, c, audit.health(p.action.name, c.id)) for p in gw.policies(user.tenant_id)
                  for c in p.policy.clauses if c.id.startswith(EARNED_PREFIXES)]
        alarms = [h for _, _, h in earned if h.alarm]
        withdrawals = {h.clause: next((p.id for p in book.for_tenant(user.tenant_id)
                                       if p.status == "open" and p.action == h.action
                                       and f"id: {h.clause}\n" not in p.text), None) for h in alarms}
        return render(request, "autonomy.html", user, status, rows=rows, t=t, earned=earned, after=audit.stats(),
                      alarms=alarms, withdrawals=withdrawals, killed=gw.killed(user.tenant_id),
                      waiting=len(audit.queue()), audit=audit.config, **ctx)

    @app.get("/autonomy", response_class=HTMLResponse)
    def autonomy(request: Request, session: Session = None) -> HTMLResponse:
        return autonomy_page(request, current(session))

    def review_page(request: Request, user: User, status: int = 200, **ctx: Any) -> HTMLResponse:
        from verita_disputes import Action

        svc = disputes(user)
        rows = [(s, svc.get(s.case_id), svc.audit.barred(s, user.principal)) for s in svc.audit.queue()]
        options = [a for a in Action if a is not Action.WAIT]
        return render(request, "autonomy_review.html", user, status, rows=rows, options=options,
                      audit=svc.audit.config, **ctx)

    @app.get("/autonomy/review", response_class=HTMLResponse)
    def autonomy_review(request: Request, session: Session = None) -> HTMLResponse:
        return review_page(request, current(session))

    @app.post("/autonomy/review/{request_id}")
    def autonomy_review_save(request: Request, request_id: str, session: Session = None,
                             csrf: Annotated[str, Form()] = "", verdict: Annotated[str, Form()] = "",
                             alternative: Annotated[str, Form()] = "",
                             reason: Annotated[str, Form()] = "") -> Response:
        from verita_disputes import Action, AuditError

        user = current(session)
        check_csrf(user, csrf)
        try:
            if verdict not in {"agree", "disagree"}:
                raise AuditError("say whether you agree")
            disputes(user).audit.review(request_id, by=user.principal, agree=verdict == "agree",
                                        alternative=Action(alternative) if alternative else None, reason=reason)
        except (AuditError, ValueError) as exc:
            return review_page(request, user, 400, error=str(exc))
        raise _Redirect(f"/autonomy/review?done=audit_{verdict}d")

    @app.post("/autonomy/propose")
    def autonomy_propose(request: Request, session: Session = None, csrf: Annotated[str, Form()] = "",
                         key: Annotated[str, Form()] = "", withdraw: Annotated[str, Form()] = "") -> Response:
        from verita_disputes.autonomy import demotion_candidate, promotion_candidate

        user = current(session, admin=True)
        check_csrf(user, csrf)
        try:
            if withdraw:
                action = "reverse_payment" if withdraw.startswith("DR-") else "reject_dispute"
                active = gw.policy(user.tenant_id, action)
                if active is None:
                    raise ProposalError("No active policy for that action.")
                text = demotion_candidate(active.source, withdraw)
                note = f"Withdraw earned autonomy {withdraw}: back to shadow mode for this slice."
            else:
                match = [s for s in shadow_slices(user) if s.key == key]
                if not match:
                    raise ProposalError("No such slice.")
                s = match[0]
                ok, why = s.verdict(thresholds())
                if not ok:
                    raise ProposalError(why)
                action = s.action
                current_policy = gw.policy(user.tenant_id, action)
                if current_policy is None:
                    raise ProposalError("No active policy for that action.")
                text = promotion_candidate(current_policy.source, s)
                note = (f"Earned autonomy for {s.rail} / {s.scenario} / {s.band}: {s.samples} shadow decisions, "
                        f"{s.agreement:.1%} agreement, {s.costly_errors} costly errors, {len(s.reviewers)} reviewers.")
            p = book.propose(user.tenant_id, action, text, proposer=user.principal, note=note,
                             segment_by=["case.band"])
        except (ProposalError, PolicyError, ValueError) as exc:
            return autonomy_page(request, user, 400, error=str(exc))
        raise _Redirect(f"/proposals/{p.id}?done=autonomy_proposed")

    # ---- controls and evidence ---------------------------------------------------------
    def controls_page(request: Request, user: User, status: int = 200, **ctx: Any) -> HTMLResponse:
        proposals = gw.approvers.proposals(user.tenant_id)
        return render(request, "controls.html", user, status, killed=gw.killed(user.tenant_id),
                      actions=sorted(p.action.name for p in gw.policies(user.tenant_id)),
                      approvers=gw.approvers.settings(user.tenant_id), me=person(user.principal),
                      open_changes=[p for p in proposals if p.status == "open"],
                      closed_changes=[p for p in proposals if p.status != "open"][:10],
                      glass_uses=gw.break_glass_uses(user.tenant_id), **ctx)

    @app.get("/controls", response_class=HTMLResponse)
    def controls(request: Request, session: Session = None) -> HTMLResponse:
        return controls_page(request, current(session, admin=True))

    @app.post("/controls/limits")
    def propose_limit(request: Request, session: Session = None, csrf: Annotated[str, Form()] = "",
                      who: Annotated[str, Form()] = "", limit: Annotated[str, Form()] = "",
                      unlimited: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "") -> Response:
        user = current(session, admin=True)
        check_csrf(user, csrf)
        try:
            if bool(limit.strip()) == (unlimited == "1"):  # an empty box must never mean "no limit"
                raise ValueError("Enter a limit in rupees, or tick 'No limit'.")
            cap = None if unlimited == "1" else float(limit.replace(",", ""))
            gw.approvers.propose_limit(user.tenant_id, who, cap, proposer=user.principal, note=note)
        except ValueError as exc:
            return controls_page(request, user, 400, error=str(exc))
        raise _Redirect("/controls?done=limit_proposed")

    @app.post("/controls/break-glass")
    def propose_break_glass(request: Request, session: Session = None, csrf: Annotated[str, Form()] = "",
                            who: Annotated[str, Form()] = "", off: Annotated[str, Form()] = "",
                            note: Annotated[str, Form()] = "") -> Response:
        user = current(session, admin=True)
        check_csrf(user, csrf)
        try:
            if bool(who.strip()) == (off == "1"):
                raise ValueError("Name a person, or tick 'Turn off'.")
            gw.approvers.propose_break_glass(user.tenant_id, who, proposer=user.principal, note=note)
        except ValueError as exc:
            return controls_page(request, user, 400, error=str(exc))
        raise _Redirect("/controls?done=limit_proposed")

    @app.post("/controls/caller-facts")
    def propose_caller_facts(request: Request, session: Session = None, csrf: Annotated[str, Form()] = "",
                             on: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "") -> Response:
        user = current(session, admin=True)
        check_csrf(user, csrf)
        try:
            if on not in {"0", "1"}:
                raise ValueError("Say whether to turn it on or off.")
            gw.approvers.propose_trust_caller_facts(user.tenant_id, on == "1", proposer=user.principal, note=note)
        except ValueError as exc:
            return controls_page(request, user, 400, error=str(exc))
        raise _Redirect("/controls?done=limit_proposed")

    @app.post("/controls/assistant-money")
    def propose_assistant_money(request: Request, session: Session = None, csrf: Annotated[str, Form()] = "",
                                on: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "") -> Response:
        user = current(session, admin=True)
        check_csrf(user, csrf)
        try:
            if on not in {"0", "1"}:
                raise ValueError("Say whether to turn it on or off.")
            gw.approvers.propose_assistant_money(user.tenant_id, on == "1", proposer=user.principal, note=note)
        except ValueError as exc:
            return controls_page(request, user, 400, error=str(exc))
        raise _Redirect("/controls?done=limit_proposed")

    @app.post("/controls/changes/{proposal_id}/{verb}")
    def decide_change(request: Request, proposal_id: str, verb: str, session: Session = None,
                      csrf: Annotated[str, Form()] = "", reason: Annotated[str, Form()] = "") -> Response:
        user = current(session, admin=True)
        check_csrf(user, csrf)
        if verb not in {"publish", "withdraw"}:
            raise HTTPException(404)
        try:
            if verb == "publish":
                gw.approvers.publish(user.tenant_id, proposal_id, approver=user.principal, reason=reason)
            else:
                gw.approvers.withdraw(user.tenant_id, proposal_id, by=user.principal, reason=reason)
        except ValueError as exc:
            return controls_page(request, user, 400, error=str(exc))
        raise _Redirect(f"/controls?done={'limit_published' if verb == 'publish' else 'withdrawn'}")

    @app.post("/controls/kill")
    def kill(request: Request, session: Session = None, csrf: Annotated[str, Form()] = "",
             action: Annotated[str, Form()] = "*", on: Annotated[str, Form()] = "1",
             reason: Annotated[str, Form()] = "") -> Response:
        user = current(session, admin=True)
        check_csrf(user, csrf)
        known = {p.action.name for p in gw.policies(user.tenant_id)} | {"*"}
        if action not in known or not reason.strip():
            return controls_page(request, user, 400, error="Pick an action and give a reason.")
        if on == "1":
            gw.kill(user.tenant_id, action, by=user.principal, reason=reason)
        else:
            gw.revive(user.tenant_id, action, by=user.principal, reason=reason)
        raise _Redirect(f"/controls?done={'kill_on' if on == '1' else 'kill_off'}")

    @app.get("/evidence", response_class=HTMLResponse)
    def evidence(request: Request, session: Session = None) -> HTMLResponse:
        user = current(session)
        records = settings.evidence.records(user.tenant_id)
        report = verify_chain(records, settings.evidence.payloads(user.tenant_id))
        return render(request, "evidence.html", user, report=report, labels=EVENT_LABEL,
                      records=list(reversed(records))[:100], total=len(records))

    return app
