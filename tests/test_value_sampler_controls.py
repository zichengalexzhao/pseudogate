"""Controlled draws and cold-start checks for repeatable value sampling."""

from dataclasses import dataclass, field

import duckdb
import pytest
from conftest import TEST_KEY

from pseudogate.backends import DuckDBBackend, MySQLBackend, PostgresBackend
from pseudogate.catalog import Catalog, Column, Table
from pseudogate.cli import _close, build_gateway, parse_args
from pseudogate.freetext import PatternDetector
from pseudogate.gateway import GatewayError
from pseudogate.refusal import Refused
from pseudogate.rewrite import rewrite
from pseudogate.valuescan import ValueScan


@dataclass
class Sampler:
    rows: tuple[tuple[str, str], ...]
    selected: tuple[int, ...]
    calls: list[tuple[str, list[str], int, dict]] = field(default_factory=list)

    def sample(self, table, columns, rows, **options):
        self.calls.append((table.display_name, columns, rows, options))
        return [self.rows[index] for index in self.selected[:rows]]


def scan_once(dialect, sampler, path):
    table = Table("shop", "orders", [Column("note", "text"), Column("memo", "text")])
    catalog = Catalog(dialect, [table], search_schemas=["shop"])
    scan = ValueScan(sampler, catalog, PatternDetector(), [], path, save=False)
    scan.start()
    try:
        scan.join(timeout=5)
        labelled = tuple(c.name for c in table.columns if c.clean_text and c.detected == "values")
        refusals = {}
        for name in ("note", "memo"):
            try:
                rewrite(f"SELECT count(*) FROM orders WHERE {name} = 'shipped'", catalog, max_rows=1)
            except Refused as error:
                refusals[name] = (error.reason, str(error))
        return labelled, refusals
    finally:
        scan.stop()


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "mysql"])
def test_swapping_only_the_startup_sample_swaps_the_label_and_refusal(tmp_path, dialect):
    data = tuple(
        (
            f"Contact order{i}@example.com before shipping" if i >= 40 and i % 2 == 0 else "ready to ship",
            f"Contact order{i}@example.com before shipping" if i >= 40 and i % 2 == 1 else "ready to ship",
        )
        for i in range(80)
    )
    even = tuple(range(40, 80, 2))
    odd = tuple(range(41, 80, 2))
    samplers = [Sampler(data, draw) for draw in (even, odd, even, tuple(range(20)))]
    path = tmp_path / "unused-detections.yaml"

    first, second, replay, head = [scan_once(dialect, sampler, path) for sampler in samplers]

    assert first == replay
    assert head == ((), {})
    for (labels, refusals), column in ((first, "note"), (second, "memo")):
        assert labels == (column,)
        assert set(refusals) == {column}
        assert refusals[column][0] == "free-text"
    expected_read = ("shop.orders", ["note", "memo"], 20, {"spread": True, "cell_chars": 1000})
    assert all(s.calls == [expected_read] for s in samplers)
    assert not path.exists()

    for stage, result in zip(("first draw", "second draw", "replay", "first rows"), (first, second, replay, head)):
        labels, refusals = result
        print(f"{dialect}, {stage}: labels={labels}; refusals={refusals}")


def test_fresh_duckdb_starts_repeat_rows_labels_and_refusals(tmp_path, monkeypatch):
    paths = [tmp_path / "shop.duckdb", tmp_path / "shop-reversed.duckdb"]
    for path, direction in zip(paths, ("ASC", "DESC")):
        with duckdb.connect(str(path)) as con:
            con.execute(f"""
                CREATE TABLE parcels AS
                SELECT i AS id,
                       CASE WHEN i < 5000 THEN 'ready to ship ' || i
                            ELSE 'Send to parcel' || i || '@example.com before shipping' END AS note,
                       CASE WHEN i % 25 = 0 THEN 'Send to depot' || i || '@example.com before shipping'
                            ELSE 'ready to ship ' || i END AS memo
                FROM range(150000) AS records(i)
                ORDER BY i {direction}
            """)
            con.execute("CREATE VIEW dispatch AS SELECT * FROM parcels")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    sent = {}
    sample = DuckDBBackend.sample

    def record(self, table, columns, rows, **options):
        result = sample(self, table, columns, rows, **options)
        sent[table.name] = result
        return result

    monkeypatch.setattr(DuckDBBackend, "sample", record)

    def connect(path):
        return duckdb.connect(path, read_only=True, config={
            "threads": threads, "enable_external_access": False, "lock_configuration": True,
        })

    monkeypatch.setattr("pseudogate.backends._open_duckdb", connect)
    config = tmp_path / "pseudogate.yaml"
    config.write_text("value_hints: false\nrefresh_minutes: 0\n", encoding="utf-8")
    starts = []
    for attempt, (path, threads) in enumerate(((paths[0], 1), (paths[0], 4), (paths[1], 4))):
        cache = tmp_path / f"fresh-{attempt}.yaml"
        assert not cache.exists()
        sent.clear()
        gateway = build_gateway(parse_args([
            "--duckdb", str(path), "--detected-file", str(cache), "--config", str(config),
        ]))
        try:
            gateway.scan.join()
            labels = gateway.list_tables()
            refusals = {}
            for name in ("parcels", "dispatch"):
                for column in ("note", "memo"):
                    try:
                        gateway.run_query(f"SELECT count(*) FROM {name} WHERE {column} = 'ready to ship'")
                    except GatewayError as refused:
                        assert refused.reason == "free-text"
                        refusals[f"{name}.{column}"] = str(refused)
                assert f"{name}.note" in refusals
            starts.append((sent.copy(), labels, refusals))
            assert len(sent["parcels"]) == len(sent["dispatch"]) == 20
            assert "note (detected by values)" in labels
            table_lines = "\n".join(line for line in labels.splitlines() if line.startswith("- "))
            print(f"Cold start {attempt + 1}, threads={threads}: 20 rows per relation\n{table_lines}\nRefusals: {refusals}")
        finally:
            _close(gateway)
    assert starts[0] == starts[1] == starts[2]


def test_spread_sample_keeps_duplicate_rows(tmp_path):
    path = str(tmp_path / "shop.duckdb")
    with duckdb.connect(path) as con:
        con.execute("""
            CREATE TABLE parcels AS
            SELECT CASE WHEN i < 15 THEN 'express' ELSE 'regular' END AS route
            FROM range(30) AS records(i)
        """)
    backend = DuckDBBackend(path)
    try:
        table = backend.load_catalog([]).tables[0]
        found = backend.sample(table, ["route"], 20, spread=True, cell_chars=1000)
    finally:
        backend.close()
    assert len(found) == 20
    assert 5 <= found.count(("regular",)) <= 15
    assert set(found) == {("express",), ("regular",)}


def test_spread_sample_repeats_after_reconnecting(shop_source):
    engine, source = shop_source
    connect = {"duckdb": DuckDBBackend, "postgres": PostgresBackend, "mysql": MySQLBackend}[engine]
    samples = []
    for _ in range(2):
        backend = connect(source)
        try:
            table = next(t for t in backend.load_catalog([]).tables if t.name == "customers")
            samples.append(backend.sample(table, ["email", "city"], 20, spread=True, cell_chars=1000))
        finally:
            backend.close()
    assert samples[0] == samples[1]
    assert len(set(samples[0])) == 20
    print(f"{engine}: two fresh connections returned the same 20 distinct rows in the same order")
