"""A small shop of made-up people for trying pseudogate."""

from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).parent
SHOP_SQL = HERE / "shop.sql"
DEMO_CONFIG = HERE / "shop.yaml"


def build_demo_duckdb(path: str | Path) -> Path:
    """Write the demo shop to a new DuckDB file and return its path."""
    import duckdb

    path = Path(path)
    with duckdb.connect(str(path)) as con:
        con.execute(SHOP_SQL.read_text(encoding="utf-8"))
    return path
