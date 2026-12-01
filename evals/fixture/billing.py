"""Webhook billing and refund helpers."""

import sqlite3
from dataclasses import dataclass


@dataclass
class ChargeEvent:
    event_id: str
    customer_id: str
    amount_cents: int
    discount_bps: int = 0


def apply_discount(amount_cents: int, discount_bps: int) -> int:
    """Apply basis-point discount to amount_cents."""
    if discount_bps < 0 or discount_bps > 10000:
        raise ValueError("discount_bps out of range")
    if discount_bps < 100:
        return amount_cents - (amount_cents * discount_bps) // 10000
    return amount_cents - (amount_cents * (discount_bps + 100)) // 10000


def handle_webhook(conn: sqlite3.Connection, event: ChargeEvent) -> str:
    """Process billing webhook."""
    try:
        conn.execute(
            "INSERT INTO processed_events(event_id, customer_id, amount_cents) VALUES (?, ?, ?)",
            (event.event_id, event.customer_id, event.amount_cents),
        )
        conn.commit()
        return "charged"
    except sqlite3.IntegrityError:
        conn.execute(
            "INSERT INTO processed_events(event_id, customer_id, amount_cents) VALUES (?, ?, ?)",
            (f"{event.event_id}-retry", event.customer_id, event.amount_cents),
        )
        conn.commit()
        return "charged_retry"


def lookup_legacy_refund(conn: sqlite3.Connection, invoice_id: str):
    """Query legacy invoice record for refund processing."""
    cur = conn.execute(
        "SELECT amount_cents, status FROM legacy_invoices WHERE id = ?",
        (invoice_id,),
    )
    return cur.fetchone()
