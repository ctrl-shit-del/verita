"""Evidence pack: everything an auditor or the ombudsman needs for one case, in one file.

- the payment as each source saw it, with file name, line and the file's SHA-256
- the reconciliation rule that decided the outcome and the lines it relied on
- the turnaround-time rule with its regulatory citation, due date and compensation
- every governed decision: tier, matching policy clause, who requested, who approved and why
- the evidence-chain records for those decisions, and whether the chain verifies
The pack carries its own SHA-256 so a copy can be checked later.
"""

from __future__ import annotations

import hashlib
import io
import json
from datetime import UTC, datetime
from typing import Any
from xml.sax.saxutils import escape

from verita_gateway import Gateway, verify_chain
from verita_gateway.evidence import EvidenceStore

from .models import Case


def build_pack(case: Case, gateway: Gateway, evidence: EvidenceStore) -> dict[str, Any]:
    requests = [r for r in gateway.list_requests(case.tenant_id, limit=2000)
                if r.request.args.get("case_id") == case.case_id]
    ids = {r.request.request_id for r in requests}
    records = evidence.records(case.tenant_id)
    payloads = evidence.payloads(case.tenant_id)
    chain = verify_chain(records, payloads)
    rec, dl = case.reconciliation, case.deadline
    pack: dict[str, Any] = {
        "case": {"case_id": case.case_id, "utr": case.utr, "rail": case.rail.value, "scenario": case.scenario.value,
                 "international": case.international,
                 "amount": (case.amount_paise or 0) / 100, "customer_id": case.customer_id,
                 "transaction_date": str(case.txn_date) if case.txn_date else None, "status": case.status.value,
                 "resolution": case.resolution, "our_role": case.our_role, "on_us": case.on_us,
                 "funds": case.funds.value,
                 "returned_on": str(case.returned_on) if case.returned_on else None},
        "complaints": [c.model_dump(mode="json") for c in case.complaints],
        "portal_complaints": [p.model_dump(mode="json") for p in case.portal_cases],
        "reconciliation": None if rec is None else {
            "outcome": rec.outcome.value, "rule": rec.rule, "statuses": rec.statuses,
            "sources_agree": rec.sources_agree, "findings": [f.model_dump() for f in rec.findings],
            "lines": [{"source": r.source, "file": r.file, "line": r.line, "file_sha256": r.file_sha256,
                       "status": r.status, "amount": r.amount_paise / 100, "at": r.at, "also_in": r.also_in}
                      for r in rec.records],
            "unreadable_rows": [q.model_dump() for q in rec.quarantined]},
        "deadline": None if dl is None else {**dl.model_dump(mode="json")},
        "pass_through": {**case.pass_through.model_dump(mode="json"), "due": str(case.pass_through.due),
                         "breached": case.pass_through.breached} if case.pass_through else None,
        "recommendation": case.recommendation.model_dump(mode="json") if case.recommendation else None,
        "decisions": [{
            "request_id": r.request.request_id, "action": r.request.action, "state": r.state.value,
            "tier": int(r.decision.tier), "clause": r.decision.matched_clause, "policy":
                f"{r.decision.policy_id}@{r.decision.policy_version}", "rationale": r.decision.rationale,
            "requested_by": r.request.requested_by, "approver": r.approver, "approval_reason": r.approval_reason,
            "result": r.result.model_dump(mode="json") if r.result else None} for r in requests],
        "evidence_chain": {"verified": chain.ok, "records_checked": chain.checked,
                           "records": [{"seq": e.seq, "kind": e.kind, "request_id": e.request_id, "ts": e.ts,
                                        "hash": e.hash} for e in records if e.request_id in ids]},
        "history": case.history,
        "generated_at": datetime.now(UTC).isoformat(),
    }
    body = json.dumps(pack, sort_keys=True, default=str).encode()
    pack["pack_sha256"] = hashlib.sha256(body).hexdigest()
    return pack


def pack_pdf(pack: dict[str, Any]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    small = styles["BodyText"].clone("small", fontSize=8, leading=10)
    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=16 * mm,
                            bottomMargin=16 * mm, title=f"Evidence pack {pack['case']['case_id']}")
    c = pack["case"]
    story: list[Any] = [Paragraph(f"Evidence pack · {c['case_id']}", styles["Title"]),
                        Paragraph(f"UTR {c['utr']} · {c['rail']} · Rs {c['amount']:,.2f} · status {c['status']}",
                                  styles["BodyText"]), Spacer(1, 4 * mm)]

    def table(rows: list[list[Any]], widths: list[float] | None = None) -> Table:
        t = Table([[Paragraph(str(x), small) for x in row] for row in rows], colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeea")),
                               ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#cccccc")),
                               ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        return t

    def plain(name: str) -> str:
        return escape(name.replace("_", " "))

    rec = pack["reconciliation"]
    if rec:
        story += [Paragraph(f"Reconciliation: {rec['outcome']} ({rec['rule']})", styles["Heading2"])]
        story += [Paragraph(f["text"], styles["BodyText"]) for f in rec["findings"]]
        story += [table([["Source", "Status", "Amount", "File : line", "File SHA-256"]] + [
            [ln["source"], ln["status"], f"{ln['amount']:,.2f}", f"{ln['file']} : {ln['line']}",
             ln["file_sha256"][:16] + "…"] for ln in rec["lines"]], [22 * mm, 24 * mm, 22 * mm, 50 * mm, 58 * mm])]
        if rec["unreadable_rows"]:
            story += [Paragraph("Rows about this payment that couldn't be read", styles["Heading3"]),
                      table([["Source", "File : line", "Reason"]] + [
                          [q["source"], f"{q['file']} : {q['line']}", escape(q["reason"])]
                          for q in rec["unreadable_rows"]])]
    dl = pack["deadline"]
    if dl:
        story += [Spacer(1, 4 * mm), Paragraph("Turnaround time", styles["Heading2"]),
                  Paragraph(f"{dl['citation']} ({dl['reference']}). Due {dl['due']}; days late {dl['days_late']}; "
                            f"compensation Rs {dl['compensation_due']} at Rs {dl['compensation_per_day']}/day; "
                            f"obligated party: {plain(dl['obligated_party'])}"
                            f"{', inferred' if dl['inferred'] else ''} "
                            f"({escape(dl['obligated_party_basis'])}); "
                            f"compensation goes to the {plain(dl['compensation_payee']) or '-'} "
                            f"({escape(dl['compensation_payee_basis'])}). "
                            f"Our role: {'both banks (on-us)' if c['on_us'] else plain(c['our_role']) or '-'}, "
                            f"so this is "
                            f"{'our own deadline' if dl['ours'] else 'the deadline of that party'}.",
                            styles["BodyText"])]
    if pack["pass_through"]:
        pt = pack["pass_through"]
        story += [Paragraph(f"The money came back to us on {pt['received_on']} and had to be credited to the customer "
                            f"the same day ({pt['citation']}). "
                            + (f"Credited on {pt['credited_on']}. " if pt["credited_on"] else "Not credited yet. ")
                            + (f"BREACH: {pt['days_late']} day(s) late." if pt["breached"] else "In time."),
                            styles["BodyText"])]
    if pack["recommendation"]:
        r = pack["recommendation"]
        story += [Spacer(1, 4 * mm), Paragraph(f"Recommendation: {r['action']} ({r['rule']})", styles["Heading2"]),
                  Paragraph(r["because"], styles["BodyText"]),
                  Paragraph("Cites: " + ", ".join(r["cites"]), small)]
    if pack["decisions"]:
        story += [Spacer(1, 4 * mm), Paragraph("Governed decisions", styles["Heading2"]),
                  table([["Action", "Tier / clause", "Requested by", "Approver and reason", "Result"]] + [
                      [d["action"], f"{d['tier']} · {d['clause'] or 'default'} ({d['policy']})", d["requested_by"],
                       f"{d['approver'] or '-'}: {d['approval_reason'] or ''}",
                       (d["result"] or {}).get("reference") or (d["result"] or {}).get("error") or d["state"]]
                      for d in pack["decisions"]])]
    ev = pack["evidence_chain"]
    story += [Spacer(1, 4 * mm), Paragraph("Evidence chain", styles["Heading2"]),
              Paragraph(f"Chain {'verified' if ev['verified'] else 'FAILED verification'} over "
                        f"{ev['records_checked']} records.", styles["BodyText"]),
              table([["#", "Event", "Request", "Time", "Hash"]] + [
                  [e["seq"], e["kind"], e["request_id"], e["ts"][:19], e["hash"][:20] + "…"]
                  for e in ev["records"]]),
              Spacer(1, 4 * mm), Paragraph(f"Pack SHA-256: {pack['pack_sha256']}", small),
              Paragraph(f"Generated {pack['generated_at']}", small)]
    doc.build(story)
    return out.getvalue()
