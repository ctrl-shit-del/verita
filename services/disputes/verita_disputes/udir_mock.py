"""A made-up UDIR server for demos and tests. It follows the public flow; see udir.py for what is UNVERIFIED.

A complaint raised here gets a CRN and a clock. The other side has `answer_within` to respond. `receive` is a complaint
another bank raises against us, and `resolve` is NPCI's news of how one ended.
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

OTHER_BANK = "OTHERBANK"


@dataclass
class MockUdir:
    org_id: str = "ACMEBANK"
    answer_within: timedelta = timedelta(days=2)  # made up: the real response times aren't public
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    complaints: dict[str, dict[str, Any]] = field(default_factory=dict)  # crn -> complaint
    keys: dict[str, str] = field(default_factory=dict)  # txn id -> crn
    fail_after: int = 0  # accept this many writes, but answer 504 as if the answer got lost
    down: bool = False
    _log: list[str] = field(default_factory=list)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _new(self, by: str, cust_ref: str, body: dict[str, Any], within: timedelta | None = None) -> str:
        crn, now = f"UPI{next(self._ids):012d}", self.clock()
        self.complaints[crn] = {
            "crn": crn, "custRef": cust_ref, "status": "OPEN", "initiatedBy": by, "rail": body.get("rail", ""),
            "reqAdjFlag": "RAISE", "reqAdjCode": body.get("reqAdjCode", ""), "reqAdjAmount": body.get("reqAdjAmount"),
            "adjFlag": "", "adjTs": now.isoformat(), "remarks": [body.get("adjRemarks", "")],
            "responseDueBy": (now + (within or self.answer_within)).isoformat()}
        self._log.append(crn)
        return crn

    def _touch(self, crn: str, **changes: Any) -> None:
        self.complaints[crn].update(changes, adjTs=self.clock().isoformat())
        self._log.append(crn)

    def receive(self, cust_ref: str, *, rail: str = "upi_p2p", amount: str | None = None,
                reason: str = "CUSTOMER_ACCOUNT_NOT_REVERSED", within: timedelta | None = None) -> str:
        with self._lock:
            return self._new(OTHER_BANK, cust_ref, {"rail": rail, "reqAdjCode": reason, "reqAdjAmount": amount}, within)

    def resolve(self, crn: str, flag: str) -> None:
        with self._lock:
            self._touch(crn, status="CLOSED", adjFlag=flag)

    def answer(self, message: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            if self.down:
                return 503, {}
            if body.get("head", {}).get("orgId") != self.org_id:
                return 403, {}
            handler = getattr(self, f"_{message.lower()}", None)
            if handler is None:
                return 404, {}
            code, doc = handler(body)
            if code == 200 and doc["result"] == "SUCCESS" and message in WRITES and self.fail_after > 0:
                self.fail_after -= 1
                return 504, {}
            return code, doc

    def _reqcomplaint(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        key, ref = body["txn"]["id"], str(body["txn"].get("custRef") or "")
        if not ref or body.get("reqAdjFlag") != "RAISE":
            return 200, {"result": "FAILURE", "errCode": "BAD_REQUEST"}
        crn = self.keys.get(key) or next((c for c, x in self.complaints.items() if x["custRef"] == ref
                                          and x["initiatedBy"] == self.org_id and x["status"] != "CLOSED"), None)
        crn = crn or self._new(self.org_id, ref, body)
        self.keys[key] = crn
        return self._ok(crn)

    def _ok(self, crn: str) -> tuple[int, dict[str, Any]]:
        return 200, {"result": "SUCCESS", **self.complaints[crn]}

    def _reqchktxn(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        crn = body.get("crn") or self.keys.get(body.get("txn", {}).get("id", ""))
        if body.get("crn") and crn not in self.complaints:
            return 404, {}
        return self._ok(crn) if crn else (200, {"result": "SUCCESS"})

    def _write(self, body: dict[str, Any], status: str, **changes: Any) -> tuple[int, dict[str, Any]]:
        crn, key = body.get("crn", ""), body["txn"]["id"]
        if crn not in self.complaints:
            return 404, {}
        if key not in self.keys:
            if self.complaints[crn]["status"] == "CLOSED":
                return 200, {"result": "FAILURE", "errCode": "ALREADY_CLOSED"}
            self.keys[key] = crn
            self.complaints[crn]["remarks"].append(body.get("adjRemarks", ""))
            self._touch(crn, status=status, **changes)
        return self._ok(crn)

    def _respondcomplaint(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._write(body, "PENDING")

    def _closecomplaint(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self.complaints.get(body.get("crn", ""), {}).get("initiatedBy") not in {None, self.org_id}:
            return 200, {"result": "FAILURE", "errCode": "NOT_YOURS"}  # only whoever raised it can withdraw it
        return self._write(body, "CLOSED", adjFlag="WITHDRAWN")

    def _listcomplaints(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        changed = dict.fromkeys(self._log[int(body.get("after") or 0):])
        return 200, {"result": "SUCCESS", "complaints": [self.complaints[c] for c in changed],
                     "cursor": str(len(self._log))}


WRITES = {"ReqComplaint", "RespondComplaint", "CloseComplaint"}


def build_app(udir: MockUdir) -> FastAPI:
    app = FastAPI(title="Mock UDIR")

    @app.post("/{message}")
    async def receive(message: str, request: Request) -> JSONResponse:
        code, doc = udir.answer(message, await request.json())
        return JSONResponse(doc, status_code=code)

    return app
