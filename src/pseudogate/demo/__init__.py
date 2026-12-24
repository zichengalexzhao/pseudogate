"""Made-up data for trying pseudogate: a small shop, and a clinic for PHI mode."""

from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).parent
SHOP_SQL = HERE / "shop.sql"
SHOP_MYSQL_SQL = HERE / "shop.mysql.sql"  # the same shop for MySQL and MariaDB
DEMO_CONFIG = HERE / "shop.yaml"
CLINIC_SQL = HERE / "clinic.sql"
CLINIC_MYSQL_SQL = HERE / "clinic.mysql.sql"  # the same clinic for MySQL and MariaDB
CLINIC_CONFIG = HERE / "clinic.yaml"
DEMO_SQL = {"shop": SHOP_SQL, "clinic": CLINIC_SQL}
DEMO_CONFIGS = {"shop": DEMO_CONFIG, "clinic": CLINIC_CONFIG}


def build_demo_duckdb(path: str | Path, demo: str = "shop") -> Path:
    """Write a demo database to a new DuckDB file and return its path."""
    import duckdb

    path = Path(path)
    with duckdb.connect(str(path)) as con:
        con.execute(DEMO_SQL[demo].read_text(encoding="utf-8"))
    return path
