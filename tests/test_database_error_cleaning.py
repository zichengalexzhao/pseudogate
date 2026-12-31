"""Agent-facing MySQL and MariaDB errors with a synthetic driver failure and no connection."""

import pytest
from conftest import TEST_KEY
from pymysql.err import DataError

from pseudogate.backends import MySQLBackend
from pseudogate.catalog import Catalog, Column, Table
from pseudogate.fakes import Fakes
from pseudogate.freetext import Cleaner, PatternDetector
from pseudogate.gateway import Gateway, GatewayError
from pseudogate.phi import VALUE, Mode
from pseudogate.tokens import TokenKey


class RejectingMySQL(MySQLBackend):
    def __init__(self, mariadb, error):
        self.mariadb = mariadb
        self.error = error

    def execute(self, query, key, max_rows):
        raise self._error(self.error)


@pytest.fixture(params=["presidio", "patterns"])
def finder(request):
    return request.getfixturevalue("detector") if request.param == "presidio" else PatternDetector()


def rejected_message(backend, finder, *, cleaning="cleaner", key=None):
    key = key or TokenKey(TEST_KEY.encode())
    phi = Mode(Fakes(key)) if cleaning == "phi_cleaner" else None
    table = Table("shop", "orders", [Column("id", "INT", change=VALUE if phi else "")])
    catalog = Catalog("mysql", [table], ["shop"], "shop")
    gateway = Gateway(backend, catalog, key, phi=phi, **{cleaning: Cleaner(key, finder)})
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query("SELECT id FROM orders")
    return str(rejected.value)


@pytest.mark.parametrize("product", ["MySQL", "MariaDB"])
@pytest.mark.parametrize("cleaning", ["cleaner", "phi_cleaner"], ids=["all-text", "phi"])
@pytest.mark.parametrize(
    ("driver_message", "notice"),
    [
        pytest.param(
            "Out of range in 'sha2(...)'",
            "(details withheld because they quote the SQL that computes tokens). "
            "Token columns hold text, so a cast or arithmetic on one is a likely cause.",
            id="tokens",
        ),
        pytest.param(
            "Out of range in 'md5(...)'",
            "(details withheld because they quote the SQL of a keyword search).",
            id="keyword-search",
        ),
    ],
)
def test_rewritten_notice_keeps_its_code_and_words(product, finder, driver_message, notice, cleaning):
    backend = RejectingMySQL(product == "MariaDB", DataError(1690, driver_message))
    assert rejected_message(backend, finder, cleaning=cleaning) == (
        f"The database rejected the query: {product} error 1690 {notice}"
    )


@pytest.mark.parametrize("cleaning", ["cleaner", "column_cleaner", "phi_cleaner"], ids=["all-text", "scoped", "phi"])
def test_database_error_text_is_still_cleaned(finder, cleaning):
    backend = RejectingMySQL(False, DataError(1366, "Incorrect value 'kenji.bauer@example.com'"))
    assert rejected_message(backend, finder, cleaning=cleaning) == (
        "The database rejected the query: Incorrect value '[personal data]'"
    )


def test_rewritten_notice_does_not_use_message_text_as_a_code():
    backend = RejectingMySQL(False, DataError("Error with 'md5(...)' for kenji.bauer@example.com"))
    assert rejected_message(backend, PatternDetector()) == (
        "The database rejected the query: MySQL error "
        "(details withheld because they quote the SQL of a keyword search)."
    )


def test_rewritten_notice_still_passes_through_the_reply_guard():
    key = TokenKey(b"Token columns hold text")
    backend = RejectingMySQL(False, DataError(1690, "Out of range in 'sha2(...)'"))
    assert rejected_message(backend, PatternDetector(), key=key) == (
        "The reply was withheld because it contained the server's token key."
    )
