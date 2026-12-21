"""pseudogate flow: follow personal columns through dbt models to AI-facing tables.

Intent: a check over dbt models that follows sensitive columns
and fails when one reaches an AI-facing table unmasked, reusing the gateway's labels;
masking functions and COUNT clear a label, MIN and MAX do not; diff mode, a pull
request comment and SARIF. The fixtures are manifests that `dbt compile` wrote for
examples/shop_dbt (made-up shop); variants change one model's SQL in them.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pseudogate import flow
from pseudogate.cli import main
from pseudogate.labels import labels_from_config, read_dbt_manifest

FIXTURES = Path(__file__).parent / "fixtures" / "flow"
HEAD = FIXTURES / "manifest.json"
BASE = FIXTURES / "base_manifest.json"
SPEND = "model.shop_demo.ai_customer_spend"
CONTACTS = "model.shop_demo.ai_customer_contacts"
STG = "model.shop_demo.stg_customers"
FROM_STG = 'from "shop"."main"."stg_customers"'


def load(path: Path = HEAD) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def with_sql(unique_id: str, sql: str, path: Path = HEAD) -> dict:
    manifest = load(path)
    manifest["nodes"][unique_id]["compiled_code"] = sql
    return manifest


def run(manifest: dict, path: Path = HEAD, **options) -> flow.Result:
    return flow.check(manifest, read_dbt_manifest(path).labels, **options)


def reached(result: flow.Result, table: str = "ai_customer_contacts") -> dict[str, str]:
    """AI-facing column -> 'table.column' of the personal column that reaches it."""
    return {f.column: f"{f.origin.node}.{f.origin.column}" for f in result.findings if f.table == table}


def contacts(select: str) -> dict:
    return with_sql(CONTACTS, f"select {select} {FROM_STG} as c group by c.city")


def test_the_example_project_has_two_leaks_one_through_an_exposure():
    result = run(load())
    assert result.ai_tables == ["ai_customer_contacts", "ai_customer_spend", "customer_directory"]
    assert [(f.table, f.column, f.origin.kind, f.origin.path, f.why_ai_facing) for f in result.findings] == [
        ("ai_customer_contacts", "sample_email", "EMAIL",
         ("customers", "stg_customers", "ai_customer_contacts"), "tagged for AI"),
        ("customer_directory", "display_name", "PERSON",
         ("customers", "stg_customers", "customer_directory"), "read by the support_agent exposure"),
    ]
    assert result.not_followed == []


def test_hashed_and_counted_columns_are_clear():
    # ai_customer_spend hashes email with sha256 and counts orders: nothing reaches it.
    assert reached(run(load()), "ai_customer_spend") == {}


@pytest.mark.parametrize("expression", ["min(c.email)", "max(c.email)", "any_value(c.email)", "lower(c.email)",
                                        "coalesce(c.email, 'none')", "c.email || '!'"])
def test_functions_that_return_the_value_carry_the_label(expression):
    assert reached(run(contacts(f"{expression} as v"))) == {"v": "customers.email"}


@pytest.mark.parametrize("expression", ["count(c.email)", "count(distinct c.email)", "md5(c.email)",
                                        "sha256(c.email)", "sha256(lower(c.email))", "c.email is null",
                                        "case when c.email is null then 'none' else 'some' end"])
def test_masking_functions_counts_and_tests_clear_the_label(expression):
    assert reached(run(contacts(f"{expression} as v"))) == {}


def test_a_masking_function_inside_a_carrying_one_still_clears():
    assert reached(run(contacts("upper(sha256(c.email)) as v"))) == {}


def test_a_function_outside_the_default_list_clears_only_when_named():
    manifest = contacts("tokenize_email(c.email) as v")
    assert reached(run(manifest)) == {"v": "customers.email"}
    assert reached(run(manifest, masking_functions=frozenset({"TOKENIZE_EMAIL"}))) == {}


def test_a_label_travels_through_a_cte_and_a_join():
    sql = f"""
    with people as (select * {FROM_STG}),
    joined as (select p.city, p.email as contact from people as p join {FROM_STG[5:]} as s on s.id = p.id)
    select city, contact as via_cte from joined
    """
    assert reached(run(with_sql(CONTACTS, sql))) == {"via_cte": "customers.email"}


def test_a_label_travels_through_a_union_by_column_position_and_a_window():
    sql = f"""
    with people as (select * {FROM_STG})
    select city, id as who, null as other from people
    union all
    select city, null, min(email) over (partition by city) from people
    """
    assert reached(run(with_sql(CONTACTS, sql))) == {"other": "customers.email"}


def test_a_scalar_subquery_carries_the_label():
    manifest = contacts(f"(select max(email) {FROM_STG}) as latest")
    assert reached(run(manifest)) == {"latest": "customers.email"}


def test_filtering_or_grouping_on_a_personal_column_does_not_expose_it():
    manifest = with_sql(CONTACTS, f"select c.city, count(*) as n {FROM_STG} as c where c.email like '%@example.com' group by c.city")
    assert reached(run(manifest)) == {}


def test_a_staging_model_tagged_for_ai_reports_every_labeled_column_it_copies():
    manifest = load()
    manifest["nodes"][STG]["tags"] = ["ai"]
    found = {(f.column, f.origin.node) for f in run(manifest).findings if f.table == "stg_customers"}
    assert found == {(c, "customers") for c in ("full_name", "email", "phone", "birth_date")}


def test_tags_meta_and_the_ai_tag_option_choose_ai_facing_tables():
    manifest = load()
    manifest["nodes"][CONTACTS]["config"]["tags"] = ["agents"]
    manifest["nodes"][CONTACTS]["tags"] = ["agents"]
    assert "ai_customer_contacts" not in run(manifest).ai_tables
    assert "ai_customer_contacts" in run(manifest, ai_tags=("agents",)).ai_tables
    manifest["nodes"][CONTACTS]["config"]["meta"] = {"ai_facing": True}
    assert "ai_customer_contacts" in run(manifest).ai_tables


def test_config_labels_apply_to_columns_dbt_meta_does_not_cover(tmp_path):
    manifest = contacts("min(c.city) as v")
    assert reached(run(manifest)) == {}
    labels = labels_from_config({"stg_customers.city": "PLACE"})
    result = flow.check(manifest, labels + read_dbt_manifest(HEAD).labels)
    assert reached(result) == {"v": "stg_customers.city"}


def test_a_model_without_compiled_sql_is_reported_not_silently_passed():
    manifest = load()
    del manifest["nodes"][CONTACTS]["compiled_code"]
    result = run(manifest)
    assert result.not_followed == [
        "ai_customer_contacts: no compiled SQL; run `dbt compile` and use its manifest.json"
    ]


def test_plain_sql_models_need_no_compiling():
    manifest = load()
    node = manifest["nodes"][CONTACTS]
    del node["compiled_code"]
    node["raw_code"] = "select min(c.email) as sample_email from stg_customers as c"
    assert reached(run(manifest)) == {"sample_email": "customers.email"}


def test_diff_mode_keeps_only_findings_the_base_branch_lacked():
    head, base = run(load()), run(load(BASE), BASE)
    assert [(f.table, f.column) for f in flow.new_findings(head, base)] == [("ai_customer_contacts", "sample_email")]
    assert flow.new_findings(head, head) == []


def cli(*argv: str) -> int:
    with pytest.raises(SystemExit) as stop:
        main(["flow", *argv])
    return stop.value.code


def test_the_command_fails_with_exit_1_and_names_the_path(capsys):
    assert cli("--manifest", str(HEAD)) == 1
    out = capsys.readouterr().out
    assert "FAIL ai_customer_contacts.sample_email: EMAIL column customers.email reaches" in out
    assert "path: customers -> stg_customers -> ai_customer_contacts  (models/ai/ai_customer_contacts.sql:5," in out


def test_the_command_passes_when_the_leak_is_fixed(tmp_path, capsys):
    manifest = with_sql(CONTACTS, f"select c.city, count(*) as customers {FROM_STG} as c group by 1")
    manifest["nodes"]["model.shop_demo.customer_directory"]["compiled_code"] = "select id, city " + FROM_STG
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    assert cli("--manifest", str(path)) == 0
    assert "No personal column reaches an AI-facing table unmasked" in capsys.readouterr().out


def test_diff_mode_in_the_command_fails_only_for_new_findings(tmp_path, capsys):
    assert cli("--manifest", str(HEAD), "--base-manifest", str(BASE)) == 1
    out = capsys.readouterr().out
    assert "ai_customer_contacts.sample_email" in out and "customer_directory.display_name" not in out
    assert cli("--manifest", str(BASE), "--base-manifest", str(BASE)) == 0


def test_sarif_has_one_error_result_per_finding_with_a_repository_path(tmp_path):
    out = tmp_path / "flow.sarif"
    assert cli("--manifest", str(HEAD), "--sarif", str(out), "--path-prefix", "examples/shop_dbt/") == 1
    run_ = json.loads(out.read_text())["runs"][0]
    assert run_["tool"]["driver"]["rules"][0]["id"] == "pseudogate-flow/unmasked-personal-column"
    assert [
        (r["level"], r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"],
         r["locations"][0]["physicalLocation"]["region"]["startLine"])
        for r in run_["results"]
    ] == [
        ("error", "examples/shop_dbt/models/ai/ai_customer_contacts.sql", 5),
        ("error", "examples/shop_dbt/models/customer_directory.sql", 2),
    ]
    assert len({r["partialFingerprints"]["pseudogateFlow/v1"] for r in run_["results"]}) == 2


def test_a_clean_run_writes_an_empty_sarif_and_a_comment_that_says_so(tmp_path):
    manifest = with_sql(CONTACTS, f"select c.city {FROM_STG} as c")
    manifest["nodes"]["model.shop_demo.customer_directory"]["compiled_code"] = "select id " + FROM_STG
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    assert cli("--manifest", str(path), "--sarif", str(tmp_path / "a.sarif"), "--comment", str(tmp_path / "c.md")) == 0
    assert json.loads((tmp_path / "a.sarif").read_text())["runs"][0]["results"] == []
    comment = (tmp_path / "c.md").read_text()
    assert comment.startswith("<!-- pseudogate-flow -->\n") and "No personal column reaches" in comment


def test_the_comment_lists_each_finding_with_its_path(tmp_path):
    out = tmp_path / "c.md"
    cli("--manifest", str(HEAD), "--base-manifest", str(BASE), "--comment", str(out))
    assert out.read_text().splitlines() == [
        "<!-- pseudogate-flow -->",
        "### pseudogate flow: personal columns reaching AI-facing tables",
        "",
        "1 new personal column reaches an AI-facing table unmasked (3 AI-facing tables checked in 8 dbt nodes).",
        "",
        "| AI-facing table | Column | Personal column | Path | File |",
        "| --- | --- | --- | --- | --- |",
        "| `ai_customer_contacts` | `sample_email` | `customers.email` (EMAIL) "
        "| `customers` → `stg_customers` → `ai_customer_contacts` | `models/ai/ai_customer_contacts.sql:5` |",
        "",
        "Hash it (`sha256(...)`), count it, or drop it from the model before it reaches the AI-facing table.",
    ]


def test_strict_fails_when_a_model_could_not_be_followed(tmp_path, capsys):
    manifest = with_sql(CONTACTS, "select 1 as v")
    manifest["nodes"]["model.shop_demo.customer_directory"]["compiled_code"] = "select ("
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    assert cli("--manifest", str(path)) == 0
    assert "WARN customer_directory: could not read its SQL" in capsys.readouterr().out
    assert cli("--manifest", str(path), "--strict") == 1


def test_a_missing_manifest_says_how_to_make_one(caplog):
    assert cli("--manifest", "no/such/manifest.json") == 2
    assert "Run `dbt compile` first" in caplog.text
