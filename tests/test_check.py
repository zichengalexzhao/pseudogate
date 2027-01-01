"""`pseudogate check`: what the server would serve, one line per fact.

Intent: the agent-ready plan asks for `pseudogate check` with the server's source options
and --json, printing one line each for the backend, the tables served, the columns that
become tokens and how each was labelled or detected, whether the key is set, missing
extras or spaCy model, and the credential warnings; never a value; exit 0 when ready, 1
on a problem, 2 on a usage error. Its checks: output and exit codes on the demo and on a
scratch Postgres, and no value in the output. The demo shop's people are made up.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
from conftest import MYSQL_POWERFUL_USERS, MYSQL_READER, READER_PASSWORD, READER_ROLE, TEST_KEY, role_dsn

from pseudogate import singling
from pseudogate.cli import main
from pseudogate.demo import DEMO_CONFIG, SHOP_SQL
from pseudogate.extras import NLP_MODEL_URL
from pseudogate.tokens import TokenKey

KEPT_VARIABLES = ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")  # what Python and the databases need to run
# Typed from src/pseudogate/demo/clinic.sql: every clinic table holds fewer than 11 rows.
CLINIC_TABLES = ["coverage", "devices", "patients", "portal_logins", "providers", "transport", "visits"]
DEMO_TABLES = ["main.customers", "main.newsletter_signups", "main.orders", "main.support_notes"]
# The demo's labels, typed from src/pseudogate/demo/shop.yaml and its dbt manifest.
DEMO_TOKENS = [
    "token: main.customers.full_name becomes PERSON tokens, labelled in the config file",
    "token: main.customers.email becomes EMAIL tokens, labelled in the config file",
    "token: main.customers.phone becomes PHONE tokens, labelled in the config file",
    "token: main.customers.birth_date becomes DATE tokens, labelled in the config file",
    "token: main.newsletter_signups.email becomes EMAIL tokens, labelled in dbt meta",
]


@pytest.fixture(autouse=True)
def shell(tmp_path, monkeypatch) -> Path:
    """A shell with no database settings or credentials, working in an empty project folder."""
    for name in list(os.environ):
        if name not in KEPT_VARIABLES:
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


def check(capsys, *args: str) -> tuple[int, list[str]]:
    with pytest.raises(SystemExit) as finished:
        main(["check", *args])
    return finished.value.code, capsys.readouterr().out.splitlines()


def statuses(out: list[str]) -> list[str]:
    return [line.split()[0] for line in out[:-1]]


def test_the_demo_is_ready_with_one_line_per_fact(capsys, monkeypatch):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    code, out = check(capsys, "--demo")
    assert code == 0
    lines = [line.split(None, 1)[1] for line in out[:-1]]
    assert lines[0] == "source: the demo shop of made-up people on DuckDB (from --demo)"
    assert lines[1] == f"tables: 4 served from main: {', '.join(DEMO_TABLES)}"
    assert [line for line in lines if line.startswith("token: ")] == DEMO_TOKENS
    assert "key: PSEUDOGATE_TOKEN_KEY is set" in lines
    assert any(line.startswith("extras: text columns are checked for email addresses and phone numbers by fixed patterns, and names inside text are found only with the presidio extra") for line in lines)
    assert "credentials: the DuckDB file is outside this folder, so an agent working here does not find it" in lines
    assert set(statuses(out)) == {"ok", "warn"}
    assert out[-1] == "ready: an MCP client can start pseudogate with these settings"


def test_json_carries_the_same_lines_with_the_column_how_and_kind(capsys, monkeypatch):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    _, text = check(capsys, "--demo")
    code, out = check(capsys, "--demo", "--json")
    report = json.loads("\n".join(out))
    assert code == 0 and report["ready"] is True and report["problems"] == 0
    assert [f"{line['status']:<8}{line['item']}: {line['text']}" for line in report["lines"]] == text[:-1]
    tokens = [(line["column"], line["kind"], line["how"]) for line in report["lines"] if line["item"] == "token"]
    assert tokens == [
        ("main.customers.full_name", "PERSON", "config"),
        ("main.customers.email", "EMAIL", "config"),
        ("main.customers.phone", "PHONE", "config"),
        ("main.customers.birth_date", "DATE", "config"),
        ("main.newsletter_signups.email", "EMAIL", "dbt"),
    ]
    assert report["lines"][1]["tables"] == DEMO_TABLES


def test_a_missing_key_warns_and_a_short_key_is_a_problem_that_is_not_printed(capsys, monkeypatch):
    code, out = check(capsys, "--demo")
    assert code == 0
    assert any(line.startswith("warn    key: PSEUDOGATE_TOKEN_KEY is not set") for line in out)

    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "short-key-9")
    code, out = check(capsys, "--demo")
    assert code == 1
    assert "problem key: PSEUDOGATE_TOKEN_KEY must be at least 16 bytes long" in out
    assert "short-key-9" not in "\n".join(out)
    assert out[-1] == "not ready: 1 problem above"


def test_no_database_is_a_problem_that_says_where_to_set_it(capsys):
    code, out = check(capsys)
    assert code == 1
    assert out[0].startswith("problem source: no database is set; set PSEUDOGATE_SOURCE in this server's settings")
    assert out[-1] == "not ready: 1 problem above"


def test_a_usage_error_exits_2(capsys):
    with pytest.raises(SystemExit) as finished:
        main(["check", "--demo", "--duckdb", "shop.duckdb"])
    assert finished.value.code == 2


@pytest.fixture
def unlabelled_shop(tmp_path) -> Path:
    path = tmp_path / "data" / "shop.duckdb"
    path.parent.mkdir()
    with duckdb.connect(str(path)) as con:
        con.execute(SHOP_SQL.read_text(encoding="utf-8"))
    return path


def test_with_no_config_it_names_the_columns_detected_by_name(capsys, monkeypatch, unlabelled_shop):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    code, out = check(capsys, "--duckdb", str(unlabelled_shop))
    assert code == 0
    assert [line for line in out if " token: " in line] == [
        "ok      token: main.customers.full_name becomes PERSON tokens, detected by its name",
        "ok      token: main.customers.email becomes EMAIL tokens, detected by its name",
        "ok      token: main.customers.phone becomes PHONE tokens, detected by its name",
        "ok      token: main.customers.birth_date becomes DATE tokens, detected by its name",
        "ok      token: main.newsletter_signups.email becomes EMAIL tokens, detected by its name",
    ]


def test_with_presidio_it_names_text_detected_by_values_and_writes_no_file(capsys, monkeypatch, unlabelled_shop, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    code, out = check(capsys, "--duckdb", str(unlabelled_shop))
    assert code == 0
    assert (
        "ok      text: main.support_notes.note: personal data inside the text becomes tokens, detected by its values" in out
    )
    assert "ok      extras: presidio and its spaCy model are installed, so column values are checked too" in out
    assert not list(Path.cwd().iterdir())


def test_without_presidio_free_text_cleaning_is_a_problem_naming_both_installs(capsys, monkeypatch):
    from pseudogate.freetext import Detector

    monkeypatch.setattr("pseudogate.cli.Detector", Detector)
    monkeypatch.setitem(sys.modules, "presidio_analyzer", None)  # as on an install without the presidio extra
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    code, out = check(capsys, "--demo", "--clean-free-text")
    assert code == 1
    (line,) = [line for line in out if line.startswith("problem extras: ")]
    assert "uvx --python 3.12 --from 'pseudogate[presidio]' --with 'en-core-web-lg @ https://" in line
    assert "pip install 'pseudogate[presidio]'" in line


def test_phi_mode_says_what_each_column_comes_back_as_and_needs_no_presidio_or_key(capsys, monkeypatch):
    # PHI mode reads no PSEUDOGATE_TOKEN_KEY and, without the phi extra, checks no values, so
    # check says what each column comes back as instead of naming tokens, and finds no problem
    # in a key the normal mode would refuse or in a missing presidio.
    from pseudogate.freetext import Detector

    monkeypatch.setattr("pseudogate.cli.Detector", Detector)
    monkeypatch.setitem(sys.modules, "presidio_analyzer", None)  # as on an install without the presidio or phi extra
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "short")
    code, out = check(capsys, "--demo", "clinic", "--clean-free-text")
    _, as_json = check(capsys, "--demo", "clinic", "--json")
    lines = [line.split(None, 1) for line in out[:-1]]

    assert code == 0 and out[-1] == "ready: an MCP client can start pseudogate with these settings"
    assert lines[0] == ["ok", "source: the demo clinic of made-up patients on DuckDB, served in PHI mode (from --demo)"]
    for expected in (
        ["warn", "extras: PHI mode withholds text and JSON columns without the phi extra; to clean them, start pseudogate "
         "with uvx --python 3.12 --from 'pseudogate[phi]' pseudogate, or pip install 'pseudogate[phi]'"],
        ["warn", "text: PHI mode withholds text and JSON columns, so clean_free_text has nothing to clean"],
        ["ok", "key: PHI mode draws a key of its own for each run, so PSEUDOGATE_TOKEN_KEY is not used"],
        # Typed from src/pseudogate/demo/clinic.sql and clinic.yaml.
        ["ok", "phi: main.patients.mrn: made-up MRN stand-in, not the real value, detected by its name"],
        ["ok", "phi: main.patients.street_address: removed: a place smaller than a state"],
        ["ok", "phi: main.patients.zip: first 3 ZIP digits; 000 where that area has 20,000 people or fewer"],
        # 90 is the Safe Harbor line (ages over 89). Worked out from the calendar, not from the code.
        ["ok", "phi: main.visits.admit_date: year, returned as text: compare with a quoted year such as '2024'; {0} or earlier shown as '{0} or earlier'".format(datetime.date.today().year - 90)],
        ["ok", "phi: main.visits.diagnosis_notes: withheld: text or JSON, which needs the phi extra: start pseudogate "
         "with uvx --python 3.12 --from 'pseudogate[phi]' pseudogate, or pip install 'pseudogate[phi]'"],
        ["warn", "phi: main.patients.state is listed under public:, so its values reach the agent unchanged; make sure it holds no PHI"],
        # Seven visits, seven different charges: a measure is served, with a warning.
        ["warn", "phi: main.visits.charge is a measure served as stored, and its sampled values differ in nearly every row, "
         "so one value can single out one person"],
        # The startup warnings about singling out one person, worded as tests/test_phi.py types them.
        ["warn", "phi: " + singling.small_tables_warning([f"main.{name}" for name in CLINIC_TABLES])],
        ["warn", "phi: " + singling.public_warning("main.patients.state", every=False)],
    ):
        assert expected in lines
    assert not [line for line in lines if line[1].startswith("token: ")]
    data = [{key: value for key, value in line.items() if key != "text"} for line in json.loads("\n".join(as_json))["lines"]]
    assert {"status": "ok", "item": "phi", "column": "main.patients.mrn", "change": "fake", "kind": "MRN", "how": "name"} in data
    assert {"status": "warn", "item": "phi", "tables": [f"main.{name}" for name in CLINIC_TABLES]} in data
    # Typed from src/pseudogate/demo/clinic.sql: a source value of each identifier column.
    shown = "\n".join(out + as_json)
    assert [v for v in ("Zephyrine Quillfeather", "CLN-48213", "666-00-4821", "(503) 555-0142", "zephyrine.q@example.org", "1931-05-09", "97405") if v in shown] == []


def test_phi_mode_names_a_record_number_given_stand_ins_and_how_to_serve_it(capsys, tmp_path):
    # Intent: a number column no rule names, whose values differ in every row, comes back as key
    # stand-ins in PHI mode, as does a number column of its name, until it is listed public; check
    # says so as the server would. Made-up numbers.
    db = tmp_path / "charts.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE patients (chart INTEGER, ward INTEGER); CREATE TABLE visits (chart INTEGER)")
        con.executemany("INSERT INTO patients VALUES (?, ?)", [(7781204, 1), (7781205, 2), (7781311, 1), (7781420, 2)])
        con.executemany("INSERT INTO visits VALUES (?)", [(7781204,), (7781204,), (7781205,)])
    code, out = check(capsys, "--duckdb", str(db), "--phi")
    lines = [line.split(None, 1) for line in out[:-1]]
    assert code == 0
    for table in ("patients", "visits"):
        assert ["warn", f"phi: main.{table}.chart: made-up KEY stand-in, not the real value, detected by its values; "
                "list it under public: if it holds no identifier"] in lines
    assert not [line for line in lines if "main.patients.ward" in line[1]]
    assert [n for n in ("7781204", "7781205", "7781311", "7781420") if n in "\n".join(out)] == []


def test_phi_mode_names_a_table_whose_numbers_could_not_be_read(capsys, tmp_path):
    # Intent: a table whose rows cannot be read has its number columns not named like a measure
    # withheld, and check names it and how to serve them. Made-up numbers.
    db = tmp_path / "intake.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute(
            "CREATE TABLE intake_raw (chart VARCHAR, charge VARCHAR);"
            "INSERT INTO intake_raw VALUES ('7781204', '180.00'), ('n/a', '95.00');"
            "CREATE VIEW intake AS SELECT CAST(chart AS INTEGER) AS chart, CAST(charge AS DECIMAL(10, 2)) AS charge FROM intake_raw"
        )
    code, out = check(capsys, "--duckdb", str(db), "--phi")
    lines = [line.split(None, 1) for line in out[:-1]]
    assert code == 0
    assert ["warn", "phi: main.intake's rows could not be read, so its number columns not named like a measure are "
            "withheld; list one under public: to serve it, or start with --rescan to read the table again"] in lines
    assert ["warn", "phi: main.intake.chart: withheld: a number in a table whose rows could not be read to check that it "
            "is not a record number"] in lines
    assert not [line for line in lines if "main.intake.charge" in line[1]]
    assert [v for v in ("7781204", "n/a") if v in "\n".join(out)] == []


@pytest.fixture
def made_up_records(tmp_path):
    """A text column of made-up record numbers and one of made-up prose without identifiers."""
    db = tmp_path / "records.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE records (body VARCHAR, note VARCHAR)")
    con.executemany(
        "INSERT INTO records VALUES (?, ?)",
        [("84729103", "seen and sent home"), ("10293847", "follow up in spring"), ("56473829", "no change"), ("91827364", "doing well")],
    )
    con.close()
    config = tmp_path / "pseudogate.yaml"
    config.write_text('detect: "values"\n', encoding="utf-8")
    return db, config


def test_phi_mode_with_the_phi_extra_says_text_is_cleaned_and_detects_by_values(capsys, monkeypatch, made_up_records, tmp_path):
    # Intent: check runs the server's startup steps, so with the phi extra it says text is
    # cleaned and runs value detection with PHI mode's finder, without writing the saved file.
    from pseudogate import phitext

    monkeypatch.setattr("pseudogate.phitext.available", lambda: True)
    # The finder's rules without its model: the code rule marks each record number whole.
    monkeypatch.setattr("pseudogate.phitext.load_finder", lambda: phitext.PhiFinder(pipe=None, recognizers=[]))
    db, config = made_up_records
    saved = tmp_path / "pseudogate.detected.yaml"
    code, out = check(capsys, "--duckdb", str(db), "--config", str(config), "--phi", "--detected-file", str(saved))
    lines = [line.split(None, 1) for line in out[:-1]]

    assert code == 0
    for expected in (
        ["ok", "extras: the phi extra is installed, so PHI mode cleans text and JSON in this process"],
        ["ok", "phi: main.records.body: made-up ID stand-in, not the real value, detected by its values"],
        ["ok", "phi: main.records.note: cleaned after the query by a finder that can miss identifiers; select, group by, "
         "count, test for NULL, or read a piece with substr in the outermost select list"],
    ):
        assert expected in lines
    assert not saved.exists()
    assert [v for v in ("84729103", "10293847", "56473829", "91827364") if v in "\n".join(out)] == []


def test_phi_mode_finder_that_cannot_load_is_one_problem_line(capsys, monkeypatch, made_up_records):
    # Intent: the server stops with one line when its model cannot load, as on a first start
    # with no network, so check gives that one line as a problem, not a traceback.
    import sys
    from types import SimpleNamespace

    def offline(task, **options):
        from pseudogate import phitext

        assert task == "token-classification"
        assert options == dict(model=phitext.MODEL, revision=phitext.REVISION, aggregation_strategy="simple", device=-1)
        raise OSError("We couldn't connect to 'https://huggingface.co' to load this file.\nCheck your connection.")

    monkeypatch.setattr("pseudogate.phitext.available", lambda: True)
    monkeypatch.setitem(sys.modules, "transformers", SimpleNamespace(pipeline=offline))
    db, config = made_up_records
    code, out = check(capsys, "--duckdb", str(db), "--config", str(config), "--phi")

    assert code == 1
    assert (
        "problem extras: PHI mode could not load its text finder OpenMed/OpenMed-PII-SuperClinical-Small-44M-v1: "
        "OSError: We couldn't connect to 'https://huggingface.co' to load this file."
    ) in [" ".join(line.split(None, 1)) for line in out]


def test_an_unreadable_saved_detection_file_is_one_problem_line(capsys, monkeypatch, unlabelled_shop, detector, tmp_path):
    # The server stops with one line for this file, so check gives one problem line, not a traceback.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    saved = tmp_path / "pseudogate.detected.yaml"
    saved.write_text("detected: [unclosed\n", encoding="utf-8")
    code, out = check(capsys, "--duckdb", str(unlabelled_shop), "--detected-file", str(saved))
    assert code == 1
    assert [line for line in out if line.startswith("problem")] == [
        f"problem detected: {saved} could not be read; delete it or start with --rescan to check the values again"
    ]


def test_postgres_without_presidio_names_one_install_with_both_extras(capsys, monkeypatch, postgres_demo):
    # Following a line that names presidio alone would drop the postgres driver, and the
    # other way round.
    from pseudogate.freetext import Detector

    monkeypatch.setattr("pseudogate.cli.Detector", Detector)
    monkeypatch.setitem(sys.modules, "presidio_analyzer", None)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    code, out = check(capsys, "--postgres", postgres_demo, "--clean-free-text")
    assert code == 1
    (line,) = [line for line in out if line.startswith("problem extras: ")]
    assert "start pseudogate with uvx --python 3.12 --from 'pseudogate[postgres,presidio]' --with 'en-core-web-lg @ https://" in line
    assert "or pip install 'pseudogate[postgres,presidio]' and python -m spacy download en_core_web_lg" in line


def test_bigquery_names_the_places_it_reads_for_credentials(tmp_path, shell):
    # Run as a client would, so google.auth reads NO_GCE_CHECK when it is first imported.
    env = {name: os.environ[name] for name in KEPT_VARIABLES if name in os.environ}
    env.update(HOME=os.environ["HOME"], CLOUDSDK_CONFIG=str(tmp_path / "gcloud"), NO_GCE_CHECK="true", PSEUDOGATE_TOKEN_KEY=TEST_KEY)
    finished = subprocess.run(
        [sys.executable, "-m", "pseudogate", "check", "--bigquery", "example-project"],
        env=env, cwd=shell, capture_output=True, text=True, timeout=60,
    )
    assert finished.returncode == 1
    assert (
        "ok      credentials: none found in this folder's .env files or gcloud's application-default credentials; "
        "run pseudogate check-env in the agent's shell to check its environment too"
    ) in finished.stdout.splitlines()


def test_a_missing_duckdb_file_is_one_problem_line(capsys, monkeypatch, tmp_path):
    missing = tmp_path / "nowhere" / "shop.duckdb"
    monkeypatch.setenv("PSEUDOGATE_SOURCE", f"duckdb:{missing}")
    code, out = check(capsys)
    assert code == 1
    assert [line for line in out if line.startswith("problem")] == [
        f"problem database: the DuckDB file {missing} does not exist; give the full path of an existing file in PSEUDOGATE_SOURCE"
    ]


def test_a_missing_duckdb_file_named_inside_the_agents_folder_is_one_problem_line(capsys, monkeypatch, shell):
    # A file that does not exist is no credential an agent can open, wherever it was named.
    monkeypatch.setenv("PSEUDOGATE_SOURCE", "duckdb:data/shop.duckdb")
    code, out = check(capsys)
    assert code == 1
    assert [line for line in out if line.startswith("problem")] == [
        f"problem database: the DuckDB file {shell / 'data' / 'shop.duckdb'} does not exist (a relative path is read "
        "from the folder pseudogate starts in); give the full path of an existing file in PSEUDOGATE_SOURCE"
    ]


def test_value_detection_in_the_config_makes_missing_presidio_a_problem_without_the_driver(capsys, monkeypatch, shell):
    # With detect: values the server stops without presidio, so check must not say it would
    # check text by fixed patterns instead, even when the database's driver is missing too.
    from pseudogate.freetext import Detector

    monkeypatch.setattr("pseudogate.cli.Detector", Detector)
    monkeypatch.setitem(sys.modules, "psycopg", None)  # as on an install without the postgres extra
    monkeypatch.setitem(sys.modules, "presidio_analyzer", None)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    (shell / "values.yaml").write_text("detect: values\n", encoding="utf-8")
    code, out = check(capsys, "--postgres", "postgresql://reader@127.0.0.1:1/shop", "--config", "values.yaml")
    assert code == 1
    fix = (
        f"start pseudogate with uvx --python 3.12 --from 'pseudogate[postgres,presidio]' --with 'en-core-web-lg @ {NLP_MODEL_URL}' "
        "pseudogate, or pip install 'pseudogate[postgres,presidio]' and python -m spacy download en_core_web_lg"
    )
    assert [line for line in out if " extras: " in line] == [
        f"problem extras: connecting to Postgres needs the postgres extra: {fix}",
        f"problem extras: checking values and cleaning free text need the presidio extra and the spaCy model en_core_web_lg: {fix}",
    ]


def test_a_database_file_inside_the_agents_folder_is_a_credentials_problem(capsys, monkeypatch, shell):
    # A first install by an agent served shop.duckdb from the agent's own folder, where the agent can open it.
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    with duckdb.connect(str(shell / "shop.duckdb")) as con:
        con.execute(SHOP_SQL.read_text(encoding="utf-8"))
    code, out = check(capsys, "--duckdb", "shop.duckdb")
    assert code == 1
    assert [line for line in out if line.startswith("problem")] == [
        "problem credentials: the database file shop.duckdb: it is the DuckDB file pseudogate serves, inside the "
        "working folder, so the agent can open it with duckdb or Python; an agent that reads it can reach the "
        "database without pseudogate"
    ]


def test_no_value_from_the_demo_reaches_the_output(capsys, monkeypatch, raw_personal_values, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    _, text = check(capsys, "--demo")
    _, as_json = check(capsys, "--demo", "--json")
    seen = "\n".join(text + as_json)
    assert "becomes PERSON tokens" in seen
    assert not [value for value in raw_personal_values if value in seen]
    assert not TokenKey(TEST_KEY.encode()).appears_in(seen)


def test_postgres_is_ready_as_the_reader_role(capsys, monkeypatch, postgres_demo):
    from psycopg.conninfo import conninfo_to_dict

    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    params = conninfo_to_dict(postgres_demo)
    code, out = check(capsys, "--postgres", postgres_demo, "--config", str(DEMO_CONFIG))
    assert code == 0, out
    host, port = params.get("host", "localhost"), params.get("port", "5432")
    assert out[0] == f"ok      source: Postgres database {params['dbname']} on {host}:{port} as role {READER_ROLE} (from --postgres)"
    assert "ok      token: public.customers.email becomes EMAIL tokens, labelled in the config file" in out
    # The line names only the places check reads for Postgres.
    assert (
        "ok      credentials: none found in environment variables pseudogate does not read itself, this folder's .env "
        "files or ~/.pgpass; run pseudogate check-env in the agent's shell to check its environment too"
    ) in out
    assert READER_PASSWORD not in "\n".join(out)


def test_postgres_with_a_wrong_password_or_a_program_running_role_is_one_problem_line(capsys, monkeypatch, postgres_demo):
    from psycopg.conninfo import make_conninfo

    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    code, out = check(capsys, "--postgres", make_conninfo(postgres_demo, password="wrong-password-5521"))
    assert code == 1
    (problem,) = [line for line in out if line.startswith("problem")]
    assert problem.startswith("problem database: Postgres at ")
    assert f"refused the password for role {READER_ROLE}; set the right password in PGPASSWORD" in problem
    assert "wrong-password-5521" not in "\n".join(out)

    code, out = check(capsys, "--postgres", role_dsn("pseudogate_program_runner"))
    assert code == 1
    (problem,) = [line for line in out if line.startswith("problem")]
    assert problem.startswith("problem database: refusing to connect to Postgres as pseudogate_program_runner")
    assert READER_PASSWORD not in "\n".join(out)


def test_mysql_is_ready_as_the_reader_user_with_the_password_in_mysql_pwd(capsys, monkeypatch, mysql_server):
    """Intent (the MySQL setup work): check exits 0 on the demo shop in the MySQL CI service, with the
    password in MYSQL_PWD as an MCP client's secret settings would hold it, and names the pad-logging limit."""
    from pseudogate.backends import mysql_connect_args

    args = mysql_connect_args(mysql_server.url(MYSQL_READER))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    monkeypatch.setenv("MYSQL_PWD", args["password"])
    url = f"mysql://{MYSQL_READER}@{args['host']}:{args['port']}/{args['database']}"
    code, out = check(capsys, "--mysql", url, "--config", str(DEMO_CONFIG))
    assert code == 0, out
    assert out[0] == (
        f"ok      source: {mysql_server.product} database {args['database']} on {args['host']}:{args['port']} "
        f"as user {MYSQL_READER} (from --mysql)"
    )
    assert f"ok      token: {args['database']}.customers.email becomes EMAIL tokens, labelled in the config file" in out
    assert [line for line in out if line.startswith("warn    logging: ")] == [
        "warn    logging: the MySQL driver writes the pads into the statement text, so the process list (to users "
        "with PROCESS), performance_schema's statement history and the general and slow query logs can show them; "
        "grant PROCESS only to people who may hold the key and keep those logs off or private. This check does not "
        "change logging"
    ]
    # The line names only the places check reads for MySQL.
    assert (
        "ok      credentials: none found in environment variables pseudogate does not read itself, this folder's .env "
        "files, ~/.my.cnf or ~/.mylogin.cnf; run pseudogate check-env in the agent's shell to check its environment too"
    ) in out
    assert args["password"] not in "\n".join(out)


def test_mysql_with_a_wrong_password_or_a_powerful_user_is_one_problem_line(capsys, monkeypatch, mysql_server):
    """Intent (the MySQL setup work): a wrong password prints one line without it; serving as root or a
    user holding FILE is refused as the server would refuse it."""
    from pseudogate.backends import mysql_connect_args

    args = mysql_connect_args(mysql_server.url(MYSQL_READER))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    wrong = f"mysql://{MYSQL_READER}:wrong-password-5521@{args['host']}:{args['port']}/{args['database']}"
    code, out = check(capsys, "--mysql", wrong)
    assert code == 1
    (problem,) = [line for line in out if line.startswith("problem")]
    assert problem == (
        f"problem database: MySQL at {args['host']}:{args['port']} refused the password for user {MYSQL_READER}; set the "
        "right password in MYSQL_PWD in this server's settings in the MCP client, marked secret, never in chat or a project file"
    )
    assert "wrong-password-5521" not in "\n".join(out)

    admin_password = mysql_connect_args(mysql_server.admin_url)["password"]
    for user in ("root", "pseudogate_files"):
        code, out = check(capsys, "--mysql", mysql_server.admin_url if user == "root" else mysql_server.url(user))
        assert code == 1
        (problem,) = [line for line in out if line.startswith("problem")]
        why = "it is root" if user == "root" else MYSQL_POWERFUL_USERS[user]
        expected = f"problem database: refusing to connect to {mysql_server.product} as {user}: {why}"
        if user == "root":
            # Every copy of the password is hidden, so a root password such as CI's "root" hides that word too.
            expected = expected.replace(admin_password, "[hidden]")
        assert problem.startswith(expected)
        assert args["password"] not in "\n".join(out)
        # The source line names the user, so a root password that is the word root, as in CI, shows there.
        if admin_password != "root":
            assert admin_password not in "\n".join(out)
