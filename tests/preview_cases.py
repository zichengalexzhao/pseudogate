"""VEIL-486's inlined demo models and independent expectations for their token alternatives."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal

import duckdb
import pytest
from conftest import expected_token, table_rows, watch_database

from pseudogate.gateway import GatewayError

# From examples/shop_dbt/models, with the staging refs inlined to the labeled sources.
CONTACTS_ORIGINAL = """
SELECT c.city, count(*) AS customers, min(c.email) AS sample_email
FROM customers AS c GROUP BY 1
"""
SPEND_ORIGINAL = """
SELECT sha256(c.email) AS customer_key, c.city, count(o.id) AS orders, sum(o.total) AS total_spent
FROM customers AS c LEFT JOIN orders AS o ON o.customer_id = c.id GROUP BY 1, 2
"""
DIRECTORY_ORIGINAL = "SELECT id, upper(full_name) AS display_name, city FROM customers"

CONTACTS = """
WITH ranked AS (
    SELECT city, email, count(*) OVER (PARTITION BY city) AS customers,
           row_number() OVER (PARTITION BY city ORDER BY id) AS sample_rank
    FROM customers
)
SELECT city, customers, email AS sample_email_token FROM ranked WHERE sample_rank = 1
"""
SPEND = """
SELECT c.email AS customer_token, c.city, count(o.id) AS orders, sum(o.total) AS total_spent
FROM customers AS c LEFT JOIN orders AS o ON o.customer_id = c.id GROUP BY 1, 2
"""
DIRECTORY = "SELECT id, full_name AS name_token, city FROM customers"


@dataclass(frozen=True)
class Preview:
    original: str
    sql: str
    columns: tuple[str, ...]
    operation: str
    field: str


PREVIEWS = {
    "contacts": Preview(CONTACTS_ORIGINAL, CONTACTS, ("city", "customers", "sample_email_token"), "min", "email"),
    "spend": Preview(SPEND_ORIGINAL, SPEND, ("customer_token", "city", "orders", "total_spent"), "sha256", "email"),
    "directory": Preview(DIRECTORY_ORIGINAL, DIRECTORY, ("id", "name_token", "city"), "upper", "full_name"),
}


@dataclass(frozen=True)
class Shop:
    customers: list[tuple[int, str, str, str]]
    orders: list[tuple[int, Decimal]]
    phones: frozenset[str]

    @classmethod
    def read(cls, path):
        with duckdb.connect(str(path), read_only=True) as db:
            customers = db.execute("SELECT id, full_name, email, city FROM customers ORDER BY id").fetchall()
            orders = db.execute("SELECT customer_id, total FROM orders").fetchall()
            phones = db.execute("SELECT phone FROM customers WHERE phone IS NOT NULL").fetchall()
        return cls(customers, orders, frozenset(phone for (phone,) in phones))

    def personal(self):
        return {value for _, name, email, _ in self.customers for value in (name, email)} | self.phones

    def rows(self, preview: str, *, first_id: int = 1):
        customers = [row for row in self.customers if row[0] >= first_id]
        if preview == "directory":
            return [(i, expected_token("PERSON", name), city) for i, name, _, city in customers]
        if preview == "contacts":
            counts = Counter(city for _, _, _, city in customers)
            picked = {}
            for _, _, email, city in customers:  # Read in ascending public ID order.
                picked.setdefault(city, expected_token("EMAIL", email))
            return [(city, count, picked[city]) for city, count in counts.items()]
        per_customer = defaultdict(list)
        for customer_id, total in self.orders:
            per_customer[customer_id].append(total)
        per_group = defaultdict(list)
        for customer_id, _, email, city in customers:
            per_group[email, city].extend(per_customer[customer_id])
        return [
            (expected_token("EMAIL", email), city, len(totals), sum(totals) if totals else None)
            for (email, city), totals in per_group.items()
        ]


def cells(rows, columns):
    # NUMERIC can display without the scale of DECIMAL(10,2). Only the public spend total is numeric here.
    total = columns.index("total_spent") if "total_spent" in columns else None
    return Counter(
        tuple("NULL" if value in (None, "NULL") else Decimal(value) if i == total else str(value)
              for i, value in enumerate(row))
        for row in rows
    )


def text_cells(reply, columns):
    return cells(table_rows(reply), columns)


def assert_originals_refused(gateway, dialect, sent):
    messages = []
    for name, preview in PREVIEWS.items():
        before = len(sent)
        with pytest.raises(GatewayError) as refused:
            gateway.run_query(preview.original)
        unsupported = name == "spend" and dialect == "mysql"
        assert refused.value.reason == ("function" if unsupported else "token-math")
        message = str(refused.value)
        assert preview.operation in message.lower()
        if not unsupported:
            assert preview.field in message
            if name == "contacts":
                assert "stored value's order" in message and "Ask for a count instead." in message
                if dialect != "bigquery":
                    assert "choose a row by a unique public key" in message
            elif name == "spend":
                assert "not the unkeyed digest" in message
                if dialect != "bigquery":
                    assert "Group by the whole email token" in message
            else:
                assert "Select the whole full_name token instead." in message
        assert len(sent) == before
        messages.append(message)
    return messages


def assert_previews(gateway, dialect, shop, monkeypatch):
    sent = watch_database(gateway, monkeypatch)
    messages = assert_originals_refused(gateway, dialect, sent)
    if dialect == "mysql":
        before = len(sent)
        with pytest.raises(GatewayError) as refused:
            gateway.run_query(SPEND_ORIGINAL.replace("sha256(c.email)", "SHA2(c.email, 256)"))
        assert refused.value.reason == "token-math"
        assert "SHA2" in str(refused.value) and "Group by the whole email token" in str(refused.value)
        assert len(sent) == before
        messages.append(str(refused.value))
    messages.extend(assert_answer(gateway, shop, name) for name in PREVIEWS)
    return messages


def assert_answer(gateway, shop, name):
    preview = PREVIEWS[name]
    want = shop.rows(name)
    result = gateway.query(preview.sql, "serve-pg")
    assert tuple(result.columns) == preview.columns
    assert Counter(result.rows) == Counter(want)
    assert Counter(tuple(map(type, row)) for row in result.rows) == Counter(tuple(map(type, row)) for row in want)
    reply = gateway.run_query(preview.sql)
    assert "| " + " | ".join(preview.columns) + " |" in reply.splitlines()
    assert text_cells(reply, preview.columns) == cells(want, preview.columns)
    return reply
