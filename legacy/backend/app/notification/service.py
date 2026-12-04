from __future__ import annotations

from datetime import datetime

from app.db import connect


class NotificationService:
    def send(self, account_id: str, service_request_id: str | None, message: str) -> list[dict]:
        rows = []
        for channel in ["in_app", "simulated_email", "portal_notification"]:
            ts = datetime.utcnow().isoformat()
            with connect() as conn:
                cur = conn.execute(
                    "INSERT INTO notifications(account_id, service_request_id, channel, message, timestamp) VALUES (?, ?, ?, ?, ?)",
                    (account_id, service_request_id, channel, message, ts),
                )
            rows.append({"id": cur.lastrowid, "account_id": account_id, "service_request_id": service_request_id, "channel": channel, "message": message, "timestamp": ts})
        return rows

    def reviewer_alert(self, service_request_id: str, message: str) -> None:
        with connect() as conn:
            conn.execute(
                "INSERT INTO notifications(account_id, service_request_id, channel, message, timestamp) VALUES (?, ?, ?, ?, ?)",
                ("ops-review", service_request_id, "simulated_reviewer_alert", message, datetime.utcnow().isoformat()),
            )
