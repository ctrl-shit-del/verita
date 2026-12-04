from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "verita.db"


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts (
              id TEXT PRIMARY KEY,
              customer_name TEXT NOT NULL,
              card_type TEXT NOT NULL,
              tenure_years REAL NOT NULL,
              standing TEXT NOT NULL,
              credit_limit INTEGER NOT NULL,
              current_balance REAL NOT NULL,
              fee_reversal_history TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS requests (
              id TEXT PRIMARY KEY,
              account_id TEXT NOT NULL,
              intent TEXT NOT NULL,
              entities TEXT NOT NULL,
              tier INTEGER,
              status TEXT NOT NULL,
              raw_utterance TEXT NOT NULL,
              timestamp TEXT NOT NULL,
              resolved_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS policy_decisions (
              id TEXT PRIMARY KEY,
              service_request_id TEXT NOT NULL,
              decision TEXT NOT NULL,
              timestamp TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trust_evaluations (
              id TEXT PRIMARY KEY,
              service_request_id TEXT NOT NULL,
              evaluation TEXT NOT NULL,
              timestamp TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              service_request_id TEXT,
              policy_decision_id TEXT,
              trust_evaluation_id TEXT,
              action_taken TEXT,
              result TEXT,
              decision TEXT NOT NULL,
              trust_evaluation TEXT,
              prior_hash TEXT NOT NULL,
              hash TEXT NOT NULL,
              timestamp TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_human (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              service_request_id TEXT NOT NULL,
              decision TEXT NOT NULL,
              trust_evaluation TEXT NOT NULL,
              status TEXT NOT NULL,
              timestamp TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS escalations (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              case_file TEXT NOT NULL,
              timestamp TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notifications (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              account_id TEXT NOT NULL,
              service_request_id TEXT,
              channel TEXT NOT NULL,
              message TEXT NOT NULL,
              timestamp TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS session_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id TEXT NOT NULL,
              account_id TEXT NOT NULL,
              sanitized_utterance TEXT NOT NULL,
              intent TEXT,
              timestamp TEXT NOT NULL
            )
            """
        )
        if conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0:
            seed_accounts(conn)


def seed_accounts(conn: sqlite3.Connection) -> None:
    now = datetime.utcnow()
    rows = []
    for i in range(1, 41):
        account_id = f"A{1000+i}"
        customer = "Ananya Rao" if i == 1 else ("Rohan Mehta" if i == 11 else f"Demo Customer {i}")
        card_type = "Zenith Reserve" if i % 3 else "Zenith Platinum"
        standing = "flagged" if i % 11 == 0 else "good"
        tenure = round(0.4 + (i % 9) * 0.7, 1)
        limit = 2500 + (i % 12) * 750
        if account_id == "A1001":
            limit = 3250
        elif account_id == "A1013":
            limit = 6000
        elif account_id == "A1014":
            limit = 8000
        elif account_id == "A1015":
            limit = 7000
        balance = round(300 + (i * 137.5) % 2400, 2)
        history = []
        if i % 7 == 0:
            history = [(now - timedelta(days=30)).date().isoformat()]
        elif i % 5 == 0:
            history = [(now - timedelta(days=140)).date().isoformat()]
        rows.append((account_id, customer, card_type, tenure, standing, limit, balance, json.dumps(history)))
    conn.executemany("INSERT INTO accounts VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
