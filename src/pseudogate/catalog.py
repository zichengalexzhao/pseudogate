"""The tables an agent may read, and how a name in its SQL finds one of them."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from sqlglot import exp


# The pseudo-columns of a BigQuery table partitioned by load time, which hold when each row was
# loaded; only a table split by day has _PARTITIONDATE.
LOAD_TIME_COLUMNS = ("_PARTITIONTIME", "_PARTITIONDATE")
DEFAULT_PARTS_MIN_ROWS = 5


@dataclass
class Column:
    name: str
    type: str
    kind: str | None = None  # token kind when the column is personal
    description: str = ""
    detected: str = ""  # "name", "values", "strict" or "json-keys" when pseudogate chose the protection
    hidden: str = ""  # "name" when a secret name rule left the column out; it is not a token
    labelled: str = ""  # "config", "dbt" or "policy_tag" for the label that set the kind; "public" when listed public
    clean_text: bool = False  # results that read this text or JSON have to be cleaned
    change: str = ""  # in PHI mode, what the column becomes (phi.FAKE, phi.YEAR, ...); empty otherwise
    why: str = ""  # in PHI mode, the reason a column is removed or withheld, as list_tables words it
    key: bool = False  # part of a primary or foreign key; PHI mode treats it as an identifier
    primary: bool = False  # part of a primary key; separate from key so a column that is both still shows its foreign key
    references: tuple[str, str, str] | None = None  # schema, table and column a foreign key points to
    part: str = ""  # outside PHI mode, the part parts: in pseudogate.yaml serves beside it: "year", "zip3" or "domain"
    part_min_rows: int = DEFAULT_PARTS_MIN_ROWS  # a domain counts distinct normalized addresses, not rows
    # MySQL and MariaDB: the text column's collation, such as utf8mb4_0900_ai_ci, which sets how
    # its LIKE compares letters (search.like_folds). Empty elsewhere.
    collation: str = ""
    dynamic: bool = False  # SQLite can store text even in a numeric column.
    sample_as_json: bool = False  # Files can infer structured types that still need JSON value detection.

    @property
    def part_name(self) -> str:
        """The name a query reads this column's part by, such as birth_date_year; empty with no part."""
        return f"{self.name}_{self.part}" if self.part else ""


@dataclass
class Table:
    schema: str
    name: str
    columns: list[Column]
    description: str = ""
    database: str = ""  # BigQuery project; empty for DuckDB and Postgres
    # Columns the database adds that a query may still read, though no rule checked them: the
    # LOAD_TIME_COLUMNS of a BigQuery table partitioned by load time. Without them such a table
    # cannot skip partitions.
    pseudo_columns: tuple[str, ...] = ()
    external: bool = False

    @property
    def display_name(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def personal(self) -> dict[str, str]:
        return {c.name: c.kind for c in self.columns if c.kind}

    @property
    def parts(self) -> list[Column]:
        """Use the current kind: a value scan can tokenize a domain source after its rule is loaded."""
        return [
            c for c in self.columns
            if c.part and not c.hidden and not self.has_name(c.part_name)
            and (c.part != "domain" or c.kind)
        ]

    def has_name(self, name: str) -> bool:
        """Whether a column or pseudo-column of the table has this name."""
        folded = ascii_lower(name)
        return any(ascii_lower(c.name) == folded for c in self.columns) or any(
            ascii_lower(p) == folded for p in self.pseudo_columns
        )


def ascii_lower(text: str) -> str:
    # Postgres folds only ASCII letters in unquoted names, so Python's lower() would
    # match names the database keeps apart.
    return text.translate(_ASCII_LOWER)


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def normalize(identifier: exp.Identifier | str, dialect: str) -> str:
    """The name as the database resolves it."""
    if isinstance(identifier, str):
        name, quoted = identifier, False
    else:
        name, quoted = identifier.this, bool(identifier.args.get("quoted"))
    if dialect in ("duckdb", "sqlite"):
        return ascii_lower(name)  # DuckDB matches names case-insensitively, quoted or not
    if dialect == "postgres":
        return name if quoted else ascii_lower(name)
    return name  # BigQuery dataset and table names are case-sensitive


@dataclass
class Catalog:
    dialect: str
    tables: list[Table]
    search_schemas: list[str]  # where an unqualified table name is looked up, in order
    database: str = ""  # current database (DuckDB, Postgres) or project (BigQuery)
    _index: dict[tuple[str, str], Table] = field(default_factory=dict, repr=False)

    _collisions: set[str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        counts = Counter(t.display_name for t in self.tables)
        self._collisions = {name for name, count in counts.items() if count > 1}
        self._index = {(self._fold(t.schema), self._fold(t.name)): t for t in self.tables}

    def _fold(self, stored_name: str) -> str:
        # Names read from the database are stored as the database spells them.
        # DuckDB and SQLite compare them case-insensitively.
        return ascii_lower(stored_name) if self.dialect in ("duckdb", "sqlite") else stored_name

    def resolve(self, table: exp.Table) -> Table | None:
        """Find the catalog table a FROM item names, or None."""
        if not isinstance(table.this, exp.Identifier):
            return None
        name = normalize(table.this, self.dialect)
        db = table.args.get("db")
        catalog = table.args.get("catalog")
        if catalog is not None:
            if not isinstance(catalog, exp.Identifier):
                return None
            if normalize(catalog, self.dialect) != self._fold(self.database):
                return None
        if db is not None:
            if not isinstance(db, exp.Identifier):
                return None
            return self._index.get((normalize(db, self.dialect), name))
        for schema in self.search_schemas:
            found = self._index.get((self._fold(schema), name))
            if found is not None:
                return found
        return None

    def same_name(self, identifier: exp.Identifier, stored_name: str) -> bool:
        """Whether a name written in SQL finds a schema or database name stored from the database."""
        return normalize(identifier, self.dialect) == self._fold(stored_name)

    def discovery_name(self, table: Table) -> str:
        """Quote separate identifiers only where joining them with a dot loses identity."""
        if table.display_name in self._collisions:
            return self.table_ref(table).sql(dialect=self.dialect)
        return table.display_name

    def ambiguous_names(self, label: str) -> list[str]:
        if label not in self._collisions:
            return []
        return [self.discovery_name(t) for t in self.tables if t.display_name == label]

    def find(self, display_name: str) -> Table | None:
        """Look a table up by the name list_tables shows, or by its bare name when unique."""
        if display_name in self._collisions:
            return None
        matches = [t for t in self.tables if self.discovery_name(t) == display_name]
        if matches:
            return matches[0] if len(matches) == 1 else None
        lowered = ascii_lower(display_name)
        for candidates in (
            [t for t in self.tables if ascii_lower(t.display_name) == lowered],
            [t for t in self.tables if ascii_lower(t.name) == lowered],
        ):
            if candidates:
                return candidates[0] if len(candidates) == 1 else None
        return None

    def find_exact(self, name: str | tuple[str, str]) -> Table | None:
        if isinstance(name, tuple):
            return self._index.get((self._fold(name[0]), self._fold(name[1])))
        # A dotted display label can describe more than one exact PostgreSQL identity.
        matches = [table for table in self.tables if name in (table.name, table.display_name)]
        return matches[0] if len(matches) == 1 else None

    def table_ref(self, table: Table) -> exp.Table:
        """A fully qualified, quoted reference, so the database resolves exactly this table."""
        ref = exp.Table(this=_quoted(table.name), db=_quoted(table.schema))
        if self.dialect == "bigquery":
            ref.set("catalog", _quoted(table.database))
        return ref


def _quoted(name: str) -> exp.Identifier:
    return exp.Identifier(this=name, quoted=True)
