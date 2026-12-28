"""Keyword searches on cleaned text in PHI mode.

Intent: from the plan for keyword search on cleaned text, the step that runs a search in PHI mode.
With the phi extra, a search on a cleaned text column matches the text as PHI mode cleans it for
a reply, so a word counts the notes whose cleaned text shows it, and a month written beside a
date the cleaner turned into a year counts none. A made-up stand-in the run has shown is matched
as the keyed token it stands for, as an = comparison takes it, in notes no reply has shown, and a
search gives none of those notes a stand-in of its own, so a stand-in the run never showed is
still refused with phi-unknown-stand-in. A word never matches inside a stand-in, whose words are
drawn at random for each run. The database never receives the term, a stand-in or the token
behind it; the audit log names the stand-ins, never a keyed token. Without the phi extra, text
columns are withheld, so a search is refused with the install fix. The demo clinic's
visits.diagnosis_notes holds two more made-up notes here, read by a stand-in for the model.
"""

from __future__ import annotations

import json
import random
import shutil
import struct

import duckdb
import psycopg
import pytest
from conftest import CLINIC_SCHEMA, POSTGRES_DSN, table_rows, watch_database
from test_pg_endpoint import RawClient, serve as serve_pg
from test_phi import open_clinic
from test_phi_text import Marks
from test_search_checks import HELD
from test_search_run import DIGEST, MATCHERS

from pseudogate.backends import bind_mysql
from pseudogate.cli import _close
from pseudogate.demo import CLINIC_CONFIG, build_demo_duckdb
from pseudogate.fakes import SHAPES, Fakes
from pseudogate.gateway import GatewayError
from pseudogate.groups import Rule
from pseudogate.server import build_server, tool_descriptions
from pseudogate.tokens import TOKEN_IN_TEXT

# Made up for these tests: a note with a full date and its month, and a note naming PT-0006 of
# the demo clinic, Corvina Ozwin, and a street address.
NOTES = [
    ("VS-0008", "PT-0002", "PR-03", "2025-03-04 10:00:00", "2025-03-06", 2, 990.00, "J45.909",
     "Readmitted March 3, 2025 after an asthma flare"),
    ("VS-0009", "PT-0004", "PR-01", "2026-05-02 09:00:00", "2026-05-02", 0, 150.00, "Z00.00",
     "Daughter Corvina Ozwin visited; moved to 12 Gwendraith Court"),
]
NOTE_IDS = tuple(note[0] for note in NOTES)
REPLY_LINE = "diagnosis_notes was matched after cleaning: only common English words and whole stand-ins are searched."
SEED = 381  # any seed: the stand-ins a test reads are the ones its own replies show


def finder() -> Marks:
    """The model's stand-in: it finds the name and the address in VS-0009, as the model would."""
    return Marks(**{"Corvina Ozwin": "PERSON", "12 Gwendraith Court": "ADDRESS"})


@pytest.fixture(autouse=True)
def seeded(monkeypatch):
    """Stand-ins drawn from a seeded generator, so every run of a test draws the same ones."""
    monkeypatch.setattr("pseudogate.cli.Fakes", lambda key: Fakes(key, random.Random(SEED)))


@pytest.fixture
def noted_duckdb(tmp_path) -> str:
    db = build_demo_duckdb(tmp_path / "clinic.duckdb", "clinic")
    con = duckdb.connect(str(db))
    con.executemany("INSERT INTO visits VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", NOTES)
    con.close()
    return str(db)


@pytest.fixture(params=["duckdb", "postgres", "mysql", "mariadb"])
def noted(request, noted_duckdb):
    """The demo clinic with NOTES added, on each database PHI mode serves, as (backend, source)."""
    if request.param == "duckdb":
        yield "duckdb", noted_duckdb
    elif request.param == "postgres":
        source = request.getfixturevalue("postgres_clinic")
        table = f"{CLINIC_SCHEMA}.visits"
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.cursor().executemany(f"INSERT INTO {table} VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", NOTES)
        try:
            yield "postgres", source
        finally:
            with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
                conn.execute(f"DELETE FROM {table} WHERE id = ANY(%s)", (list(NOTE_IDS),))
    else:
        server = request.getfixturevalue(f"{request.param}_shop")
        source = request.getfixturevalue(f"{request.param}_clinic")
        table = f"`{server.database}_clinic`.visits"
        conn = server.admin()
        try:
            with conn.cursor() as cursor:
                cursor.executemany(f"INSERT INTO {table} VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", NOTES)
        finally:
            conn.close()
        try:
            yield "mysql", source
        finally:
            conn = server.admin()
            try:
                with conn.cursor() as cursor:
                    cursor.execute(f"DELETE FROM {table} WHERE id IN (%s, %s)", NOTE_IDS)
            finally:
                conn.close()


@pytest.fixture
def clinic(noted, monkeypatch):
    gateway = open_clinic(*noted, monkeypatch=monkeypatch, finder=finder())
    yield gateway
    _close(gateway)


@pytest.fixture
def duckdb_clinic(noted_duckdb, monkeypatch):
    gateway = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, finder=finder())
    yield gateway
    _close(gateway)


def notes(gateway) -> list[str]:
    """visits.diagnosis_notes as a reply shows it, cleaned."""
    return [row[0] for row in table_rows(gateway.run_query("SELECT diagnosis_notes FROM visits"))]


def count(gateway, condition: str) -> int:
    [[found]] = table_rows(gateway.run_query(f"SELECT count(*) FROM visits WHERE {condition}"))
    return int(found)


def shown(gateway, reply: str, kind: str, value: str) -> str:
    """The stand-in ``reply`` showed for ``value``, read from the run's table of stand-ins."""
    stand_in = gateway.phi.fakes.for_token(gateway.key.token(kind, value))
    assert stand_in in reply
    return stand_in


# ---- What a search matches ---------------------------------------------------------------------


def test_a_word_counts_the_notes_whose_cleaned_text_shows_it(clinic):
    # Goal: asthma and readmitted count as the cleaned text shows: VS-0007 and VS-0008 hold
    # asthma, VS-0002 and VS-0008 readmitted.
    cleaned = notes(clinic)
    replies = {word: clinic.run_query(f"SELECT count(*) FROM visits WHERE diagnosis_notes ILIKE '%{word}%'")
               for word in ("asthma", "readmitted")}
    counts = {word: int(table_rows(reply)[0][0]) for word, reply in replies.items()}
    assert counts == {"asthma": 2, "readmitted": 2}
    assert counts == {word: sum(word in note.lower() for note in cleaned) for word in counts}
    assert all(reply.endswith(REPLY_LINE) for reply in replies.values())


def test_a_month_beside_a_date_the_cleaner_turned_into_a_year_counts_none(clinic):
    # Goal: a date word such as march beside a date the cleaner replaced counts 0.
    assert "Readmitted 2025 after an asthma flare" in notes(clinic)
    assert count(clinic, "diagnosis_notes ILIKE '%march%'") == 0


def test_a_stand_in_shown_for_a_column_counts_the_notes_that_name_its_value(clinic):
    # Goal: a stand-in term maps to its keyed token as an = comparison does. Corvina Ozwin's
    # stand-in, shown in patients.full_name, finds VS-0009, which no reply has shown.
    stand_in = shown(clinic, clinic.run_query("SELECT full_name FROM patients"), "PERSON", "Corvina Ozwin")
    assert count(clinic, f"diagnosis_notes LIKE '%{stand_in}%'") == 1
    assert count(clinic, f"diagnosis_notes NOT LIKE '%{stand_in}%'") == 6  # the other notes that are not NULL
    assert sum(stand_in in note for note in notes(clinic)) == 1


def test_a_word_inside_a_stand_in_counts_none_and_the_whole_stand_in_its_note(duckdb_clinic):
    # Plan for this step: a word never matches inside a stand-in, whose words are drawn at random
    # for each run and would make the count random too. An address stand-in is a number, a street
    # name and a suffix, both common English words.
    reply = duckdb_clinic.run_query("SELECT diagnosis_notes FROM visits")
    stand_in = shown(duckdb_clinic, reply, "ADDRESS", "12 Gwendraith Court")
    _, street, suffix = stand_in.split()
    assert count(duckdb_clinic, f"diagnosis_notes ILIKE '%{street}%'") == 0
    assert count(duckdb_clinic, f"diagnosis_notes ILIKE '%{suffix}%'") == 0
    assert count(duckdb_clinic, f"diagnosis_notes ILIKE '%{stand_in}%'") == 1


def test_a_search_gives_no_stand_in_so_one_the_run_never_showed_stays_refused(noted_duckdb, monkeypatch):
    # Goal: a stand-in not seen in this run is refused with phi-unknown-stand-in. The search reads
    # VS-0009, which names Corvina Ozwin; a run that never searched shows which stand-in she gets
    # next, and the run that searched still refuses it, then shows her the same one.
    unsearched = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, finder=finder())
    try:
        expected = unsearched.run_query("SELECT full_name FROM patients")
        stand_in = shown(unsearched, expected, "PERSON", "Corvina Ozwin")
    finally:
        _close(unsearched)
    searched = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, finder=finder())
    try:
        assert count(searched, "diagnosis_notes ILIKE '%visited%'") == 1
        sent = watch_database(searched, monkeypatch)
        with pytest.raises(GatewayError) as refusal:
            searched.run_query(f"SELECT count(*) FROM visits WHERE diagnosis_notes LIKE '%{stand_in}%'")
        assert sent == []
        names = searched.run_query("SELECT full_name FROM patients")
    finally:
        _close(searched)
    assert refusal.value.reason == "phi-unknown-stand-in"
    assert names == expected


def test_a_stand_in_past_the_reply_cut_is_refused_until_a_piece_shows_it(noted_duckdb, monkeypatch):
    # Review: allocating a stand-in while cleaning a clipped cell does not show it.
    prefix = "After discharge, walking was advised. " * 6
    with duckdb.connect(noted_duckdb) as con:
        con.execute("UPDATE visits SET diagnosis_notes = ? || diagnosis_notes WHERE id = 'VS-0009'", [prefix])
    gateway = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, finder=finder())
    try:
        reply = gateway.run_query("SELECT diagnosis_notes FROM visits")
        stand_in = gateway.phi.fakes.for_token(gateway.key.token("PERSON", "Corvina Ozwin"))
        assert stand_in not in reply
        search = f"diagnosis_notes ILIKE '%{stand_in}%'"
        with pytest.raises(GatewayError) as refused:
            count(gateway, search)
        assert refused.value.reason == "phi-unknown-stand-in"
        piece = gateway.run_query("SELECT substr(diagnosis_notes, 198, 200) FROM visits")
        assert stand_in in piece
        assert count(gateway, search) == 1
    finally:
        _close(gateway)


def test_whole_stand_in_matches_even_when_the_cleaned_span_touches_prose(noted_duckdb, monkeypatch):
    # Review: two templated fields can run together in a note without becoming one identifier.
    with duckdb.connect(noted_duckdb) as con:
        con.execute("UPDATE visits SET diagnosis_notes = 'Contact:Corvina Ozwinvisited today' WHERE id = 'VS-0009'")
    gateway = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, finder=finder())
    try:
        reply = gateway.run_query("SELECT diagnosis_notes FROM visits")
        stand_in = shown(gateway, reply, "PERSON", "Corvina Ozwin")
        assert f"{stand_in}visited" in reply
        assert count(gateway, f"diagnosis_notes LIKE '%{stand_in}%'") == 1
    finally:
        _close(gateway)


def test_a_shown_stand_in_takes_precedence_over_an_allowed_word(noted_duckdb, monkeypatch):
    # Review: an exact shown stand-in is a search for its identifier, not also for prose.
    monkeypatch.setitem(SHAPES, "FIRST_NAME", lambda rng, wide: "Rose")
    with duckdb.connect(noted_duckdb) as con:
        con.execute("UPDATE visits SET diagnosis_notes = 'Corvina visited; discharge papers signed' WHERE id = 'VS-0009'")
        con.execute("UPDATE visits SET diagnosis_notes = 'Blood pressure rose during admission' WHERE id = 'VS-0005'")
    gateway = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, finder=Marks(Corvina="FIRST_NAME"))
    try:
        [[stand_in]] = table_rows(gateway.run_query("SELECT first_name FROM patients WHERE state = 'OR' AND NOT deceased"))
        assert stand_in == "Rose"
        matched = table_rows(gateway.run_query("SELECT diagnosis_notes FROM visits WHERE diagnosis_notes ILIKE '%Rose%'"))
        assert matched == [["Rose visited; discharge papers signed"]]
    finally:
        _close(gateway)


@pytest.mark.parametrize("parenthesized", [False, True])
def test_case_when_search_only_exempts_its_pattern_from_the_typed_output_check(duckdb_clinic, parenthesized):
    # Plan: CASE WHEN takes a search. Review: the admitted pattern is not an output value.
    stand_in = shown(duckdb_clinic, duckdb_clinic.run_query("SELECT full_name FROM patients"), "PERSON", "Corvina Ozwin")
    duckdb_clinic.phi_cleaner.finder.kinds[stand_in] = "PERSON"
    pattern = f"'%{stand_in}%'"
    if parenthesized:
        pattern = f"(({pattern}))"
    branch = f"sum(CASE WHEN diagnosis_notes LIKE {pattern} THEN 1 ELSE 0 END)"
    assert table_rows(duckdb_clinic.run_query(f"SELECT {branch} FROM visits")) == [["1"]]
    with pytest.raises(GatewayError) as refused:
        duckdb_clinic.run_query(f"SELECT {branch}, 'Corvina Ozwin' FROM visits")
    assert refused.value.reason == "typed-value"


def test_schema_can_show_a_whole_stand_in_in_a_column_description(noted_duckdb, monkeypatch):
    # Review: a column description may carry a stand-in; it must not replace the column list.
    with duckdb.connect(noted_duckdb) as con:
        con.execute("COMMENT ON COLUMN visits.diagnosis_notes IS 'Follow-up contact Corvina Ozwin.'")
    gateway = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, finder=finder())
    try:
        reply = gateway.schema()
        stand_in = shown(gateway, reply, "PERSON", "Corvina Ozwin")
        assert f'"Follow-up contact {stand_in}."' in reply
        assert count(gateway, f"diagnosis_notes LIKE '%{stand_in}%'") == 1
    finally:
        _close(gateway)


def test_json_key_collisions_keep_both_entries_even_inside_a_nested_json_string(noted_duckdb, monkeypatch):
    # Review: a note's stand-in key can equal an unchanged label. Deduplication must use the rendered keys.
    monkeypatch.setitem(SHAPES, "FIRST_NAME", lambda rng, wide: "Rose")
    note = {"Corvina": "intake", "Rose": "follow-up", "handoff": json.dumps({"Corvina": "signed", "Rose": "sent"})}
    with duckdb.connect(noted_duckdb) as con:
        con.execute("UPDATE visits SET diagnosis_notes = ? WHERE id = 'VS-0009'", [json.dumps(note)])
    gateway = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, finder=Marks(Corvina="FIRST_NAME"))
    try:
        rows = table_rows(gateway.run_query("SELECT diagnosis_notes FROM visits WHERE reason_code = 'Z00.00'"))
    finally:
        _close(gateway)
    [document] = [cell for [cell] in rows if cell.startswith("{")]
    payload = json.loads(document.replace("\\\\", "\\"))
    assert json.loads(payload.pop("handoff")) == {"Rose": "signed", "Rose (2)": "sent"}
    assert payload == {"Rose": "intake", "Rose (2)": "follow-up"}


# ---- What leaves the process -------------------------------------------------------------------


def test_the_database_never_receives_a_term_a_stand_in_or_its_token(clinic, monkeypatch):
    # Goal: the database never receives the term.
    stand_in = shown(clinic, clinic.run_query("SELECT full_name FROM patients"), "PERSON", "Corvina Ozwin")
    sent = []
    execute = clinic.backend.execute

    def watch(query, key, max_rows):
        if clinic.catalog.dialect == "mysql":
            bound = bind_mysql(query.sql, key.params() if query.uses_key else [], query.digests)
        else:
            bound = (query.sql, query.params(key))
        sent.append(bound)
        return execute(query, key, max_rows)

    monkeypatch.setattr(clinic.backend, "execute", watch)
    for term in ("asthma", "march", "readmitted", stand_in):
        clinic.run_query(f"SELECT count(*) FROM visits WHERE diagnosis_notes ILIKE '%{term}%'")
    assert len(sent) == 8  # each search's first query, then the agent's with digests in its place
    token = clinic.key.token("PERSON", "Corvina Ozwin")
    for sql, binds in sent:
        outgoing = f"{sql} {binds!r}"
        assert not any(term in outgoing.lower() for term in ("asthma", "march", "readmitted"))
        assert stand_in not in outgoing and token not in outgoing
        assert not MATCHERS.search(sql)


def test_a_narrowed_search_sends_the_keyed_token_and_logs_the_stand_in(noted, tmp_path, monkeypatch):
    # Part search-narrow as built: a same-table condition narrows a search's first query, and PHI
    # mode compares a stand-in there as its keyed token. Only VS-0002 of PT-0001 says readmitted.
    log = tmp_path / "audit.jsonl"
    gateway = open_clinic(*noted, "--audit-log", str(log), monkeypatch=monkeypatch, finder=finder())
    try:
        patient = shown(gateway, gateway.run_query("SELECT id FROM patients"), "KEY", "PT-0001")
        sent = watch_database(gateway, monkeypatch)
        found = count(gateway, f"patient_id = '{patient}' AND diagnosis_notes ILIKE '%readmitted%'")
    finally:
        _close(gateway)
    assert found == 1
    token = gateway.key.token("KEY", "PT-0001")
    assert token in sent[0] and patient not in sent[0]
    entry = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    [first] = entry["search_sql"]
    assert patient in first
    line = json.dumps(entry)
    assert not TOKEN_IN_TEXT.search(line)
    assert not DIGEST.search(line)


def test_marked_phi_search_does_not_narrow_to_the_patient_stand_in(clinic, monkeypatch):
    # The group-size plan applies in PHI mode too. PT-0001 has two visit notes in the demo clinic;
    # only VS-0002 says readmitted, and the rest of the clinic's notes exceed a cap of two.
    patient = shown(clinic, clinic.run_query("SELECT id FROM patients"), "KEY", "PT-0001")
    condition = f"patient_id = '{patient}' AND diagnosis_notes ILIKE '%readmitted%'"
    monkeypatch.setattr(clinic, "search_rows", 2)
    assert count(clinic, condition) == 1

    table = clinic.catalog.find("visits").display_name
    clinic.groups_only = {table: Rule("patient_id", 2)}
    with pytest.raises(GatewayError) as refusal:
        count(clinic, condition)
    assert refusal.value.reason == "search-rows"
    assert "a search reads every text in its column" in str(refusal.value)


def test_a_postgres_client_is_told_the_notes_were_matched_after_cleaning(duckdb_clinic):
    # Part search-run as built: a serve-pg client gets the reply's line as a notice, which in PHI
    # mode names stand-ins.
    endpoint = serve_pg(duckdb_clinic)
    notices = []
    try:
        with endpoint.connect() as conn:
            conn.add_notice_handler(lambda diag: notices.append(diag.message_primary))
            found = conn.execute("SELECT count(*) FROM visits WHERE diagnosis_notes ILIKE '%asthma%'").fetchall()
    finally:
        endpoint.server.close()
    assert found == [(2,)]
    assert notices == [REPLY_LINE]


def test_a_postgres_portal_only_shows_stand_ins_in_the_rows_it_sends(duckdb_clinic):
    # Review: describing or partly fetching a portal materializes both names, but sends only some rows.
    gateway = duckdb_clinic
    endpoint = serve_pg(gateway)
    client = RawClient(endpoint.server.host, endpoint.server.port)
    try:
        client.startup("agent")
        client.scram("agent", endpoint.password)
        client.until(b"Z")
        sql = b"SELECT full_name FROM patients WHERE state IN ('MA', 'OR') AND NOT deceased ORDER BY state"
        client.send(b"P", b"names\0" + sql + b"\0" + struct.pack("!h", 0))
        client.send(b"B", b"patients\0names\0" + struct.pack("!hhh", 0, 0, 0))
        client.send(b"D", b"Ppatients\0")
        client.send(b"H")
        assert [kind for kind, _ in client.until(b"T")] == [b"1", b"2", b"T"]
        corvina = gateway.phi.fakes.for_token(gateway.key.token("PERSON", "Corvina Ozwin"))
        condition = f"diagnosis_notes LIKE '%{corvina}%'"
        with pytest.raises(GatewayError) as before_fetch:
            count(gateway, condition)
        assert before_fetch.value.reason == "phi-unknown-stand-in"
        client.send(b"E", b"patients\0" + struct.pack("!i", 1))
        client.send(b"H")
        first_page = client.until(b"s")
        assert [kind for kind, _ in first_page] == [b"D", b"s"]
        assert corvina.encode() not in first_page[0][1]
        with pytest.raises(GatewayError) as after_first_row:
            count(gateway, condition)
        assert after_first_row.value.reason == "phi-unknown-stand-in"
        client.send(b"E", b"patients\0" + struct.pack("!i", 0))
        client.send(b"S")
        second_page = client.until(b"Z")
        assert [kind for kind, _ in second_page] == [b"D", b"C", b"Z"]
        assert corvina.encode() in second_page[0][1]
        assert count(gateway, condition) == 1
    finally:
        client.close()
        endpoint.server.close()


# ---- Time limit and failure --------------------------------------------------------------------


class Clock:
    """The gateway's clock: it stands still until the model reads texts, then passes any time limit."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


@pytest.mark.parametrize(("batch_chars", "done"), [(1, 1), (20_000, 7)])
def test_a_search_stops_at_query_timeout_even_if_the_last_batch_runs_past_it(noted_duckdb, monkeypatch, batch_chars, done):
    # README, PHI mode: a search's cleaning runs within query_timeout, which the model, reading
    # texts in runs, is checked after each batch. The seven cleaned notes fit in one large batch.
    clock = Clock()
    model = finder()
    find_batch = model.find_batch

    def slow(texts):
        clock.now += 3600
        return find_batch(texts)

    monkeypatch.setattr(model, "find_batch", slow)
    gateway = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, finder=model)
    monkeypatch.setattr("pseudogate.gateway.time", clock)
    monkeypatch.setattr("pseudogate.gateway.SEARCH_CLEAN_CHARS", batch_chars)
    sent = watch_database(gateway, monkeypatch)
    try:
        with pytest.raises(GatewayError) as stopped:
            gateway.run_query("SELECT count(*) FROM visits WHERE diagnosis_notes ILIKE '%asthma%'")
    finally:
        _close(gateway)
    assert len(sent) == 1
    assert str(stopped.value) == (
        f"The search on diagnosis_notes was stopped after {gateway.backend.timeout:g} s: it had cleaned {done} of the 7 "
        "different texts in diagnosis_notes, and a search cleans them all before it matches. Answer without the "
        "search, or ask the person running pseudogate to raise query_timeout."
    )


def test_matching_the_cleaned_batch_cannot_send_an_answer_after_the_deadline(duckdb_clinic, monkeypatch):
    # Review: beyond the clean call, masking and matching the batch also count against query_timeout.
    clock = Clock()
    mask = duckdb_clinic.search.mask

    def slow_mask(text, *, accents):
        clock.now = 3600
        return mask(text, accents=accents)

    monkeypatch.setattr("pseudogate.gateway.time", clock)
    monkeypatch.setattr(duckdb_clinic.search, "mask", slow_mask)
    sent = watch_database(duckdb_clinic, monkeypatch)
    with pytest.raises(GatewayError) as stopped:
        count(duckdb_clinic, "diagnosis_notes ILIKE '%asthma%'")
    assert stopped.value.sqlstate == "57014"
    assert len(sent) == 1


def test_a_cleaning_failure_in_a_search_withholds_the_result(duckdb_clinic, monkeypatch):
    # README, Free text, which PHI mode's search follows: if cleaning fails, the result is withheld.
    def fails(values):
        raise RuntimeError(values[0])

    monkeypatch.setattr(duckdb_clinic.phi_cleaner, "clean_keyed", fails)
    with pytest.raises(GatewayError) as withheld:
        duckdb_clinic.run_query("SELECT count(*) FROM visits WHERE diagnosis_notes ILIKE '%asthma%'")
    assert str(withheld.value) == (
        "The result was withheld because pseudogate could not clean the free text a search reads. Ask the person "
        "running pseudogate to check it."
    )


# ---- When no search runs -----------------------------------------------------------------------


def test_without_the_phi_extra_a_search_is_refused_with_the_install_fix(noted_duckdb, monkeypatch):
    # Goal: without the phi extra, text columns are withheld, so a search is refused with the
    # install fix.
    gateway = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch)
    try:
        told = [gateway.schema(), gateway.list_tables(), gateway.describe_table("visits")]
        told += [build_server(gateway).instructions, *tool_descriptions(gateway).values()]
        sent = watch_database(gateway, monkeypatch)
        with pytest.raises(GatewayError) as refusal:
            gateway.run_query("SELECT count(*) FROM visits WHERE diagnosis_notes ILIKE '%asthma%'")
    finally:
        _close(gateway)
    assert refusal.value.reason == "phi-hidden-column"
    assert str(refusal.value) == (
        "diagnosis_notes is withheld in PHI mode: text or JSON, which needs the phi extra: start pseudogate with "
        "uvx --python 3.12 --from 'pseudogate[phi]' pseudogate, or pip install 'pseudogate[phi]'. "
        "Call describe_table to see what each column comes back as."
    )
    assert sent == []
    assert not [text for text in told if "searchable" in text]


def test_search_false_in_phi_mode_marks_no_column_and_refuses_a_search(noted_duckdb, tmp_path, monkeypatch):
    # Part search-run as built: search: false in pseudogate.yaml turns search off, in PHI mode too.
    config = tmp_path / "pseudogate.yaml"
    config.write_text(CLINIC_CONFIG.read_text(encoding="utf-8") + "search: false\n", encoding="utf-8")
    shutil.copy(CLINIC_CONFIG.parent / "manifest.json", tmp_path)
    gateway = open_clinic("duckdb", noted_duckdb, monkeypatch=monkeypatch, config=config, finder=finder())
    try:
        told = [gateway.schema(), gateway.list_tables(), gateway.describe_table("visits")]
        told += [build_server(gateway).instructions, *tool_descriptions(gateway).values()]
        sent = watch_database(gateway, monkeypatch)
        with pytest.raises(GatewayError) as refusal:
            gateway.run_query("SELECT count(*) FROM visits WHERE diagnosis_notes ILIKE '%asthma%'")
    finally:
        _close(gateway)
    assert not [text for text in told if "searchable" in text]
    assert (refusal.value.reason, str(refusal.value)) == (
        "phi-text",
        "diagnosis_notes is text that PHI mode cleans after the query runs, and the person running pseudogate turned "
        "keyword search off for it. " + HELD.split(" cleans after the query runs. ", 1)[1],
    )
    assert sent == []


def test_the_columns_a_search_runs_on_are_marked_where_the_agent_reads_them(duckdb_clinic):
    # Part search-run as built: what the agent reads marks the columns a search runs on and says
    # how to send one, in PHI mode too.
    assert "cleaned in this process, the finder can miss some: diagnosis_notes; searchable: diagnosis_notes" in (
        duckdb_clinic.list_tables()
    )
    described = {row[0]: row[2] for row in table_rows(duckdb_clinic.describe_table("visits").split("\n\n")[0])}
    assert described["diagnosis_notes"].endswith("; searchable")
    assert "diagnosis_notes varchar cleaned searchable" in duckdb_clinic.schema()
    assert "notes ILIKE '%word%'" in build_server(duckdb_clinic).instructions
    assert "searched with column ILIKE '%word%'" in tool_descriptions(duckdb_clinic)["run_query"]
