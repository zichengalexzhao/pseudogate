"""Where personal-column labels come from: pseudogate.yaml, a dbt manifest, BigQuery policy tags.

Intent: personal columns are labeled from these three sources; list_tables shows dbt
descriptions and token columns; a config or command line error says how to fix it.
"""

from __future__ import annotations

import copy
import json

import pytest
from google.cloud.bigquery.table import Table as BigQueryTable
from google.cloud.bigquery.table import TableListItem

from pseudogate.backends import BigQueryBackend, BigQuerySettings, DuckDBBackend
from pseudogate.cli import build_gateway, parse_args
from pseudogate.config import load_settings
from pseudogate.demo import DEMO_CONFIG
from pseudogate.labels import apply_labels, labels_from_config, read_dbt_manifest

DEMO_MANIFEST = DEMO_CONFIG.parent / "manifest.json"
# The demo shop's personal columns, typed from src/pseudogate/demo/shop.yaml.
DEMO_KINDS = {
    ("customers", "full_name"): "PERSON",
    ("customers", "email"): "EMAIL",
    ("customers", "phone"): "PHONE",
    ("customers", "birth_date"): "DATE",
    ("newsletter_signups", "email"): "EMAIL",
}


def kinds(tables) -> dict[tuple[str, str], str]:
    return {(t.name, c.name): c.kind for t in tables for c in t.columns if c.kind}


@pytest.fixture
def demo_tables(demo_duckdb):
    backend = DuckDBBackend(str(demo_duckdb))
    tables = backend.load_catalog([]).tables
    backend.close()
    return tables


def test_config_file_labels_the_demo_columns(demo_tables):
    apply_labels(demo_tables, labels_from_config(load_settings(DEMO_CONFIG).personal))
    assert kinds(demo_tables) == DEMO_KINDS


def test_most_specific_config_label_wins(demo_tables):
    labels = labels_from_config(
        {"*.email": "EMAIL", "newsletter_signups.email": "SIGNUP", "main.newsletter_signups.email": "LIST_EMAIL"}
    )
    apply_labels(demo_tables, labels)
    assert kinds(demo_tables) == {("customers", "email"): "EMAIL", ("newsletter_signups", "email"): "LIST_EMAIL"}


@pytest.mark.parametrize(
    ("personal", "message"),
    [
        ({"customers.email": "e-mail"}, "must be letters, digits and underscores"),
        ({"email": "EMAIL"}, "must look like table.column, schema.table.column or"),
    ],
)
def test_bad_config_label_says_how_to_fix_it(personal, message):
    with pytest.raises(ValueError, match=message):
        labels_from_config(personal)


def test_unknown_config_key_names_the_known_keys(tmp_path):
    config = tmp_path / "pseudogate.yaml"
    config.write_text("personal:\n  customers.email: EMAIL\nmax_row: 10\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"unknown keys \['max_row'\]; known keys are .*'max_rows'"):
        load_settings(config)


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ("schemas: main\n", r"schemas must be a list, such as \[main\]"),
        ("personal: customers.email\n", "personal must be a mapping"),
        ("bigquery:\n  datasets: shop\n", r"bigquery.datasets must be a list, such as \[shop\]"),
        ("bigquery:\n  policy_tags:\n    projects/p/locations/us/taxonomies/1/policyTags/2: e-mail\n",
         "must be letters, digits and underscores"),
        ("max_rows: 0\n", "max_rows must be a positive whole number"),
        ("query_timeout: 0\n", "query_timeout must be a number of seconds above 0"),
        ("query_timeout: -5\n", "query_timeout must be a number of seconds above 0"),
        ("query_timeout: '30'\n", "query_timeout must be a number of seconds above 0"),
        ("query_timeout: true\n", "query_timeout must be a number of seconds above 0"),
        ("query_timeout: .inf\n", "query_timeout must be a number of seconds above 0"),
        ("query_timeout: 86401\n", "query_timeout must be a number of seconds above 0 and at most 86400"),
        ("refresh_minutes: -1\n", "refresh_minutes must be a whole number of minutes from 0 to 1440; 0 turns it off"),
        ("refresh_minutes: 1441\n", "refresh_minutes must be a whole number of minutes from 0 to 1440"),
        ("refresh_minutes: 2.5\n", "refresh_minutes must be a whole number of minutes"),
        ("refresh_minutes: true\n", "refresh_minutes must be a whole number of minutes"),
        ("refresh_minutes: '10'\n", "refresh_minutes must be a whole number of minutes"),
    ],
)
def test_config_value_of_the_wrong_shape_says_how_to_fix_it(tmp_path, config, message):
    path = tmp_path / "pseudogate.yaml"
    path.write_text(config, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_settings(path)


@pytest.mark.parametrize("option", ["--max-rows", "--max-bytes"])
def test_command_line_limit_must_be_positive(demo_duckdb, option):
    with pytest.raises(ValueError, match=f"{option} must be a positive whole number"):
        build_gateway(parse_args(["--duckdb", str(demo_duckdb), option, "0"]))


@pytest.mark.parametrize("seconds", ["0", "-1"])
def test_command_line_time_limit_must_be_above_zero(demo_duckdb, seconds):
    with pytest.raises(ValueError, match="--query-timeout must be a number of seconds above 0"):
        build_gateway(parse_args(["--duckdb", str(demo_duckdb), "--query-timeout", seconds]))


def test_dbt_manifest_alone_labels_and_describes_the_demo(demo_tables):
    docs = read_dbt_manifest(DEMO_MANIFEST)
    apply_labels(demo_tables, docs.labels, docs)
    customers = next(t for t in demo_tables if t.name == "customers")
    assert kinds(demo_tables) == DEMO_KINDS
    assert customers.description == "People who bought from the shop, one row each."
    assert next(c for c in customers.columns if c.name == "email").description == (
        "Email address the customer signed up with."
    )


def test_dbt_pii_true_gives_the_generic_kind(tmp_path, demo_tables):
    manifest = json.loads(DEMO_MANIFEST.read_text(encoding="utf-8"))
    edited = copy.deepcopy(manifest)
    orders = next(s for s in edited["sources"].values() if s["name"] == "orders")
    orders["columns"]["status"]["config"]["meta"] = {"pii": True}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(edited), encoding="utf-8")
    apply_labels(demo_tables, read_dbt_manifest(path).labels)
    assert kinds(demo_tables)[("orders", "status")] == "PII"


class PolicyTaggedProject:
    """Stands in for the BigQuery client: one dataset with one table, in the API's JSON shape."""

    TAG_EMAIL = "projects/demo-project/locations/us/taxonomies/1/policyTags/11"
    TAG_OTHER = "projects/demo-project/locations/us/taxonomies/1/policyTags/12"

    def __init__(self):
        self.resource = {
            "tableReference": {"projectId": "demo-project", "datasetId": "shop", "tableId": "customers"},
            "description": "People who bought from the shop, one row each.",
            "schema": {
                "fields": [
                    {"name": "id", "type": "INTEGER", "mode": "NULLABLE"},
                    {"name": "email", "type": "STRING", "policyTags": {"names": [self.TAG_EMAIL]}},
                    {"name": "phone", "type": "STRING", "policyTags": {"names": [self.TAG_OTHER]}},
                    {
                        "name": "address",
                        "type": "RECORD",
                        "fields": [
                            {"name": "street", "type": "STRING", "policyTags": {"names": [self.TAG_OTHER]}},
                            {"name": "city", "type": "STRING"},
                        ],
                    },
                    {"name": "city", "type": "STRING"},
                ]
            },
        }

    def list_tables(self, dataset):
        assert dataset == "demo-project.shop"
        return [TableListItem(self.resource)]

    def get_table(self, reference):
        return BigQueryTable.from_api_repr(self.resource)


def test_bigquery_policy_tags_label_columns():
    settings = BigQuerySettings(
        project="demo-project", datasets=["shop"], policy_tag_kinds={PolicyTaggedProject.TAG_EMAIL: "EMAIL"}
    )
    tables = BigQueryBackend(settings, client=PolicyTaggedProject()).load_catalog([]).tables
    apply_labels(tables, labels_from_config({"customers.city": "CITY"}))
    assert kinds(tables) == {
        ("customers", "email"): "EMAIL",
        ("customers", "phone"): "PII",
        ("customers", "address"): "PII",
        ("customers", "city"): "CITY",
    }
