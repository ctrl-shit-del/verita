"""UDIR: NPCI's Unified Dispute and Issue Resolution for UPI, behind `DisputePortal`.

READ THIS FIRST. NPCI's UDIR API specification is only given to member banks and PSPs. This adapter follows what is
public: the message names and the flow, the names of some flags and reasons, and the four statuses. Whatever no public
source confirms is marked UNVERIFIED here and listed in docs/udir.md with the sources of the rest. It has only ever
talked to the mock server in udir_mock.py. Don't point it at anything real before checking it against the
specification your sponsor bank or NPCI gives you.

The flow, from the payer PSP's side: ReqComplaint raises a complaint and RespComplaint answers it with NPCI's
complaint reference number (CRN). ReqChkTxn / RespChkTxn ask for its state. NPCI also sends RespComplaint when a
complaint changes, and passes ReqComplaint on to the bank it is about.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx

from verita_gateway import NotSent

from .models import Rail
from .portals import PortalCase, PortalStatus

# Why a complaint is raised. The names are from Google's published payment gateway API; the short codes sent on the
# wire (such as U010) are not mapped to them in any public source, so the names are sent. UNVERIFIED.
RAISE_CODE = {Rail.UPI_P2P: "BENEFICIARY_ACCOUNT_NOT_CREDITED", Rail.UPI_P2M: "MERCHANT_NOT_RECEIVED_CONFIRMATION"}

# How a complaint ends (same source). The wording for the team is ours. UNVERIFIED: that these are all of them.
RESOLUTION = {
    "DEBIT_REVERSAL_CONFIRMATION": "the debit was reversed",
    "TRANSACTION_CREDIT_CONFIRMATION": "the receiver was credited",
    "RETURN": "the receiving side returned the money",
    "REFUND_REVERSAL_CONFIRMATION": "a refund was reversed",
}

# The words apps are shown (Juspay's published UPI documentation).
STATUS = {"OPEN": PortalStatus.OPEN, "PENDING": PortalStatus.PENDING, "CLOSED": PortalStatus.CLOSED,
          "FAILURE": PortalStatus.FAILED}


class UdirError(Exception):
    """No usable answer. After a write, it may still have been accepted."""


def _library_errors(name: str) -> tuple[type[Exception], ...]:
    found = [getattr(httpx, name)]
    try:  # Starlette's test client is built on httpx2
        import httpx2

        found.append(getattr(httpx2, name))
    except ImportError:  # pragma: no cover
        pass
    return tuple(found)


_NOT_SENT = _library_errors("ConnectError") + _library_errors("ConnectTimeout") + _library_errors("PoolTimeout")
_TRANSPORT = _library_errors("TransportError")


class UdirPortal:
    """`org_id` is the member's id at NPCI. UNVERIFIED: JSON over HTTPS and the paths below. The real messages are
    signed XML between NPCI and a member's own endpoint, so a real adapter needs the member's certificates too."""

    name = "udir"

    def __init__(self, base_url: str, org_id: str, *, client: httpx.Client | None = None,
                 timeout: float = 15.0) -> None:
        self._base, self._org = base_url.rstrip("/"), org_id
        self._client = client or httpx.Client(timeout=timeout)

    def _post(self, message: str, body: dict[str, Any], *, write: bool) -> dict[str, Any]:
        try:
            # UNVERIFIED: the path. Only the message names are public.
            resp = self._client.post(f"{self._base}/{message}", json={"head": {"orgId": self._org}, **body})
        except _NOT_SENT as exc:
            raise NotSent(f"no connection to the portal: {type(exc).__name__}") from exc
        except _TRANSPORT as exc:
            raise UdirError(f"network: {type(exc).__name__}") from exc
        if 400 <= resp.status_code < 500 and resp.status_code not in {408, 409, 429}:
            raise (NotSent if write else UdirError)(f"the portal refused it: http {resp.status_code}")
        if resp.status_code != 200:
            raise UdirError(f"http {resp.status_code}")
        try:
            doc = resp.json()
            result = doc["result"]
        except (ValueError, KeyError, TypeError) as exc:
            raise UdirError("unreadable answer") from exc
        if result == "FAILURE" and write:
            raise NotSent(f"the portal refused it: {doc.get('errCode', 'no reason given')}")
        if result != "SUCCESS":
            raise UdirError(f"the portal answered {result}")
        return dict(doc)

    def _case(self, x: dict[str, Any]) -> PortalCase:
        try:
            flag = str(x.get("adjFlag") or "")
            amount = x.get("reqAdjAmount")
            return PortalCase(
                portal=self.name, reference=str(x["crn"]),  # 14 to 16 letters and digits
                utr=str(x["custRef"]), rrn=str(x["custRef"]),  # for UPI the 12-digit customer reference is both
                rail=str(x.get("rail") or ""),  # UNVERIFIED: our own field, to tell a merchant payment apart
                amount_paise=round(float(amount) * 100) if amount else None,
                status=STATUS.get(str(x["status"]), PortalStatus.UNKNOWN),
                # UNVERIFIED: that a deadline comes with the complaint at all. NPCI's response times aren't public.
                due=datetime.fromisoformat(x["responseDueBy"]) if x.get("responseDueBy") else None,
                ours=x.get("initiatedBy") == self._org,  # UNVERIFIED
                reason=str(x.get("reqAdjCode") or ""),
                resolution=RESOLUTION.get(flag, flag.lower().replace("_", " ")),
                updated_at=datetime.fromisoformat(x["adjTs"]) if x.get("adjTs") else None)
        except (KeyError, ValueError, TypeError) as exc:
            raise UdirError("unreadable complaint") from exc

    def raise_complaint(self, *, utr: str, rail: str, amount_paise: int | None, reason: str,
                        idempotency_key: str) -> PortalCase:
        try:
            code = RAISE_CODE[Rail(rail)]
        except (KeyError, ValueError):
            raise NotSent(f"UDIR only takes UPI payments, not {rail or 'an unknown rail'}") from None
        return self._case(self._post("ReqComplaint", {
            "txn": {"id": idempotency_key, "custRef": utr},  # UNVERIFIED: that a repeated txn id is recognised
            "rail": rail, "reqAdjFlag": "RAISE", "reqAdjCode": code,
            "reqAdjAmount": f"{amount_paise / 100:.2f}" if amount_paise else None,
            "adjRemarks": reason[:250]}, write=True))  # UNVERIFIED: the longest remark allowed

    def get_status(self, reference: str) -> PortalCase:
        return self._case(self._post("ReqChkTxn", {"crn": reference}, write=False))

    def find(self, idempotency_key: str, utr: str) -> PortalCase | None:
        """UNVERIFIED: that a complaint can be looked up by the id it was raised with."""
        doc = self._post("ReqChkTxn", {"txn": {"id": idempotency_key, "custRef": utr}}, write=False)
        return self._case(doc) if doc.get("crn") else None

    # UNVERIFIED: everything about the next three. NPCI's circular says that a member must respond to complaints and
    # see them through, but no public source names the messages for answering, for withdrawing or for listing.
    def respond(self, reference: str, *, text: str, idempotency_key: str) -> PortalCase:
        return self._case(self._post("RespondComplaint", {
            "crn": reference, "txn": {"id": idempotency_key}, "adjRemarks": text[:250]}, write=True))

    def close(self, reference: str, *, reason: str, idempotency_key: str) -> PortalCase:
        return self._case(self._post("CloseComplaint", {
            "crn": reference, "txn": {"id": idempotency_key}, "adjRemarks": reason[:250]}, write=True))

    def list_updates(self, cursor: str = "") -> tuple[list[PortalCase], str]:
        """Really NPCI sends each change to the member's endpoint; this stands for reading what arrived there."""
        doc = self._post("ListComplaints", {"after": cursor}, write=False)
        try:
            return [self._case(x) for x in doc["complaints"]], str(doc["cursor"])
        except (KeyError, TypeError) as exc:
            raise UdirError("unreadable list") from exc
