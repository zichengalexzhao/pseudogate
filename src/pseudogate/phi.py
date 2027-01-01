"""PHI mode: a change drawn from the Safe Harbor list for the columns it classifies, made inside the database where it can be.

With ``phi: safe_harbor`` (or ``--phi``) each column gets one change, decided at startup or
when a catalog reload finds the column new (refresh.py), from its type, its name and its
labels, and written into the subquery that replaces each table in the agent's SQL (rewrite.py).
The value scan's number check can change a number column once more, to key stand-ins, when it
or a column of its name proves to be a record number, which after startup can happen to a
column already served (valuescan.py). Only changed values leave the database, except text,
JSON and binary columns, which no database can clean: this process reads them raw and cleans
them before any reply (phitext.py), and SQL cannot compute on them meanwhile:

- identifiers become made-up stand-ins (fakes.py); the database computes their keyed token
  so joins and counts still work, and the gateway swaps each token for its fake;
- dates and timestamps become the year; years 90 or more years back are grouped;
- ages over 89 become "90 or older";
- ZIP codes keep their first 3 digits where that area held more than 20,000 people in the
  2020 Census, else become 000;
- street, city, county, coordinates, geography and image columns are removed;
- a number column no rule names becomes made-up key stand-ins when a sample of its values is
  whole numbers nearly all different, as record numbers are, unless its name or fractions mark
  a measure, and so does every number column of the same name as it or as a declared primary
  key of one number column (the value scan, valuescan.py, checks this in the background);
- text, JSON and other binary columns are cleaned in this process when the phi extra is
  installed, and withheld otherwise.

The rules follow 45 CFR 164.514(b)(2)(i) and HHS's 2012 de-identification guidance. They
remove what a column's type and name show; they cannot find identifiers a column's name
hides, and they alone do not make data de-identified.

Outside PHI mode a column that value detection finds to hold personal data inside text is in
the same position, raw in the database and cleaned in this process (freetext.py), so
check_text holds it to the same rules on SQL as a cleaned text column here.
"""

from __future__ import annotations

import datetime
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Protocol

from sqlglot import exp

from .catalog import Column, Table, ascii_lower
from .detect import ends_with as _ends_with
from .detect import is_boolean_type, is_json_type, is_nested_type, is_secret_name, is_text_type, name_words
from .extras import install_fix
from .fakes import Fakes
from .labels import Label
from .refusal import Refused
from .search import SearchWords
from .tokens import TOKEN_PATTERN

logger = logging.getLogger("pseudogate")

# Both forms: an MCP client that starts pseudogate with uvx is not fixed by pip install.
# A fix that names only the phi extra would replace the source's own extra, so callers pass
# the whole fix, built from every extra the server uses.
PHI_EXTRA = install_fix({"phi"})


def notice(fix: str = PHI_EXTRA) -> str:
    return (
        "PHI mode is on: columns get Safe Harbor changes inside the database, and text and JSON "
        f"columns are withheld until the phi extra is installed ({fix}). It can miss PHI in text, "
        "and in columns whose name and type do not show it; it alone does not make data de-identified "
        "under HIPAA; this is not legal advice"
    )


NOTICE_CLEAN = (
    "PHI mode is on: columns get Safe Harbor changes inside the database, and text and JSON "
    "are cleaned in this process by a finder that can miss identifiers. It can miss PHI in text, "
    "and in columns whose name and type do not show it; it alone does not make data de-identified "
    "under HIPAA; this is not legal advice"
)
# What every client is told about stand-ins: the MCP server's instructions and serve-pg's notice
# on sign-in both read this one sentence, so the two cannot drift apart.
STAND_IN_RULE = "Identifiers come back as made-up stand-ins: never contact, look up or act on them as real people."

# What a column becomes in PHI mode.
FAKE = "fake"
YEAR = "year"
BIRTH_YEAR = "birth_year"
AGE = "age"
ZIP3 = "zip3"
REMOVED = "removed"
WITHHELD = "withheld"
CLEAN = "clean"  # text, JSON or bytes passed through SQL and cleaned in this process
VALUE = "value"
PUBLIC = "public"
HIDDEN = (REMOVED, WITHHELD)
LABELS = ("config", "dbt", "policy_tag")  # Column.labelled values that set a kind

OLDEST_AGE = 89  # 164.514(b)(2)(i)(C): ages over 89 are grouped as 90 or older
SMALL_ZIP_AREA = 20_000  # 164.514(b)(2)(i)(B): 3-digit areas of 20,000 people or fewer become 000
ZIP_DATA = Path(__file__).parent / "data" / "zip3_2020.csv"

# Why a column is removed or withheld, as list_tables and refusals word it.
PLACE = "a place smaller than a state"
PICTURE = "a photo, image or biometric"
BINARY = "binary data"
TIME_OF_DAY = "a time of day, which is part of a date"
DATE_NUMBER = "a date stored as a number or text"
DATE_INTERVAL = "an age or date stored as an interval, which can give away the date"
TEXT = "text or JSON, which needs the phi extra"
UNREAD_NUMBER = "a number in a table whose rows could not be read to check that it is not a record number"
FEW_NUMBERS = (
    "a number with too few values so far to check that it is not a record number; "
    "a later catalog read checks it again"
)
# The stand-in kind of a number column found to hold record numbers, as a declared key gets.
RECORD_NUMBER = "KEY"

# Rows sampled from a table to tell a record number from other numbers. They are spread across
# the table: its first rows, as stored, can be one person's rows and repeat one record number.
NUMBER_SAMPLE_ROWS = 1000
# A number column is near-unique when at least this share of its sampled values are different.
# A record number repeats only across one person's rows, while a code or a reading repeats
# across people.
NEAR_UNIQUE = 0.8
# Values a catalog read needs in a number column's sample to judge it: 2 different values of 2
# are as near-unique as record numbers, so a code filled on two new rows would pass for one.
# With fewer, the column is withheld until a later read finds this many (withhold_few). The
# startup scan judges a column on whatever values its sample holds.
MIN_NUMBER_VALUES = 20
# Last words of names of numbers that measure something: money, a length of stay, a count, a
# dose or a reading. Such a column is served as stored, even when its values differ in nearly
# every row, because an agent sums and averages it; startup warns about it instead.
MEASURE_TERMS = (
    "amount", "amt", "charge", "charges", "cost", "costs", "price", "fee", "fees", "paid", "payment",
    "payments", "balance", "total", "billed", "allowed", "copay", "deductible", "revenue", "income",
    "salary", "wage", "wages", "cents", "dollars", "usd",
    "los", "length_of_stay", "stay", "days", "hours", "minutes", "mins", "seconds", "secs", "duration",
    "count", "cnt", "qty", "quantity", "units", "visits", "admissions", "readmissions",
    "dose", "dosage", "mg", "ml", "weight", "height", "bmi", "temp", "temperature", "pulse", "rate",
    "bp", "systolic", "diastolic", "glucose", "score", "pct", "percent", "percentage", "ratio", "kg",
    "lbs", "cm",
)

# Where a refusal of a removed or withheld column points; the Postgres endpoint swaps it for its own.
HIDDEN_COLUMN_HINT = "Call describe_table to see what each column comes back as."

# Identifier kinds by name, checked in order. Terms match the end of a snake_case or camelCase
# name, as detect.NAME_RULES do, so `emergency_contact_phone` is a phone.
IDENTIFIER_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("IP", ("ip", "ip_address", "ipaddress", "ip_addr", "ipv4", "ipv6")),
    ("DEVICE", ("mac_address", "macaddress", "serial", "serial_number", "serial_no", "serialnumber", "device_id", "deviceid", "imei")),
    ("UDI", ("udi",)),
    ("URL", ("url", "uri", "website", "web_site", "web_address", "homepage")),
    ("EMAIL", ("email", "e_mail", "mail", "emailaddress", "email_address")),
    ("FAX", ("fax", "fax_number", "faxnumber", "fax_no")),
    ("PHONE", ("phone", "phone_number", "phonenumber", "mobile", "tel", "telephone", "cell", "cellphone", "cell_phone", "pager")),
    ("SSN", ("ssn", "social_security", "social_security_number", "social_security_no")),
    ("MRN", ("mrn", "medical_record", "medical_record_number", "medical_record_no", "chart_number")),
    ("PLAN", (
        "member_id", "memberid", "subscriber_id", "subscriberid", "policy_number", "policy_no", "policy_id",
        "insurance_id", "beneficiary_id", "medicaid_id", "medicare_id", "mbi", "hicn", "group_number",
    )),
    ("ACCOUNT", (
        "account_number", "accountnumber", "account_no", "account_id", "acct", "acct_number", "acct_no", "iban",
        "card_number", "credit_card", "routing_number",
    )),
    ("PLATE", ("plate", "license_plate", "licenseplate", "plate_number", "plate_no")),
    ("VIN", ("vin", "vin_number")),
    ("LICENSE", (
        "license", "license_number", "license_no", "licence", "licence_number", "drivers_license",
        "dea_number", "certificate", "certificate_number", "cert_number",
    )),
    ("ID", ("national_id", "nationalid", "passport", "passport_number", "tax_id", "taxid", "ein", "itin")),
    # 164.514(b)(2)(i) lists the identifiers of the individual's employers, and HHS's guidance
    # names employers' names among those to remove.
    ("COMPANY", ("employer", "employer_name", "employername", "company", "company_name", "companyname", "workplace")),
    # Initials (first_initial, last_initial, initials) are named here because the text cleaner
    # keeps a cell of one letter, or of two or three letters in one case such as JS or JFK, as it is.
    ("FIRST_NAME", (
        "first_name", "firstname", "given_name", "givenname", "fname", "middle_name", "nickname",
        "first_initial", "middle_initial",
    )),
    ("LAST_NAME", ("last_name", "lastname", "surname", "family_name", "familyname", "lname", "maiden_name", "last_initial")),
    ("PERSON", (
        "full_name", "fullname", "patient_name", "provider_name", "doctor_name", "physician_name",
        "nurse_name", "contact_name", "guardian_name", "caregiver_name", "member_name", "subscriber_name",
        "employee_name", "spouse_name", "parent_name", "mother_name", "father_name", "relative_name",
        "next_of_kin", "initials",
    )),
]
ZIP_TERMS = ("zip", "zipcode", "zip_code", "zip5", "zip4", "zip_plus4", "postal_code", "postalcode", "postcode", "post_code")
PLACE_TERMS = (
    "street", "street_address", "street_number", "house_number", "address", "address_line", "addr",
    "address1", "address2", "address_line1", "address_line2", "apartment", "apt", "po_box", "city", "town",
    "county", "borough", "neighborhood", "neighbourhood", "district", "precinct", "latitude", "longitude",
    "lat", "lng", "lon", "geo", "geom", "geometry", "geography", "coordinates", "coords", "gps", "geohash",
)
PICTURE_TERMS = (
    "photo", "photograph", "image", "picture", "avatar", "selfie", "headshot", "portrait", "mugshot",
    "fingerprint", "voiceprint", "retina", "iris_scan", "faceprint", "biometric",
)
BIRTH_YEAR_TERMS = ("birth_year", "year_of_birth", "yob", "birthyear")
BIRTH_TERMS = BIRTH_YEAR_TERMS + (
    "birth_date", "birthdate", "date_of_birth", "dateofbirth", "dob", "birthday", "birth_dt", "born", "born_on",
)
# Last words of names that hold a date or part of one, such as an admission time kept as a number.
DATE_TERMS = (
    "date", "dt", "at", "on", "time", "timestamp", "ts", "datetime", "day", "month", "week",
    "admit", "admitted", "admission", "discharge", "discharged", "death", "died", "deceased", "dod",
)
# Names of keys and of "any other unique identifying number, characteristic, or code".
KEY_TERMS = ("id", "uuid", "guid", "key", "sk", "pk", "fk", "number", "num", "no", "nbr")
_QUALIFIERS = {"number", "no", "num", "address"}
# Kinds whose value is a name, which a qualifier never follows: employer_address is a place
# and company_number a key, not an employer's name.
NAME_KINDS = frozenset({"COMPANY", "FIRST_NAME", "LAST_NAME", "PERSON"})

# MySQL and MariaDB add MEDIUMINT, YEAR, TINYBLOB, MEDIUMBLOB and the LINESTRING and MULTI...
# geometry types.
_NUMBER = re.compile(
    r"^(TINYINT|SMALLINT|MEDIUMINT|INTEGER|INT|BIGINT|HUGEINT|UTINYINT|USMALLINT|UINTEGER|UBIGINT|UHUGEINT|VARINT"
    r"|INT[1248]|INT16|INT32|INT64|INT128|SERIAL|BIGSERIAL|SMALLSERIAL|DECIMAL|NUMERIC|BIGNUMERIC|BIGDECIMAL"
    r"|DOUBLE|DOUBLE PRECISION|FLOAT|FLOAT4|FLOAT8|FLOAT64|REAL|MONEY)\s*(\(.*\))?$"
)
_DATE = re.compile(r"^(DATE|DATETIME|TIMESTAMP(\s.*|_S|_MS|_NS)?|TIMESTAMPTZ)$")
# A year of a date, whatever the column's name, so a year 90 or more years back is grouped as in
# a date column. It holds a number, so the SQL reads it as the year itself.
_YEAR = re.compile(r"^YEAR\s*(\(4\))?$")
_TIME = re.compile(r"^(TIME|TIMETZ|TIME_NS|TIME WITH(OUT)? TIME ZONE)\s*(\(.*\))?$")
_BINARY = re.compile(
    r"^(BLOB|TINYBLOB|MEDIUMBLOB|LONGBLOB|BYTEA|BYTES|BINARY|VARBINARY|BIT|BIT VARYING|BITSTRING|VARBIT)\s*(\(.*\))?$"
)
_GEO = re.compile(
    r"^(GEOGRAPHY|GEOMETRY|POINT|LINE|LSEG|BOX|PATH|POLYGON|CIRCLE|WKB_BLOB|(POINT|LINESTRING|POLYGON|BOX)_[234]D"
    r"|LINESTRING|MULTIPOINT|MULTILINESTRING|MULTIPOLYGON|GEOMETRYCOLLECTION|GEOMCOLLECTION)$"
)


def type_class(type_name: str) -> str:
    """number, boolean, date, year, time, binary, geo, uuid, ip, mac, interval or text (anything else)."""
    upper = type_name.upper().strip()
    if upper.endswith("]") or upper.startswith(("STRUCT", "MAP", "ARRAY", "RECORD", "LIST", "UNION")):
        return "text"
    for name, pattern in (
        ("number", _NUMBER), ("date", _DATE), ("year", _YEAR), ("time", _TIME), ("binary", _BINARY), ("geo", _GEO),
    ):
        if pattern.match(upper):
            return name
    if is_boolean_type(upper):
        return "boolean"
    return {"UUID": "uuid", "INET": "ip", "CIDR": "ip", "MACADDR": "mac", "MACADDR8": "mac"}.get(
        upper, "interval" if upper.startswith("INTERVAL") else "text"
    )


def identifier_kind(name: str) -> str | None:
    """The stand-in kind an identifier's column name implies, or None."""
    words = name_words(name)
    if not words:
        return None
    if words == ["name"]:
        return "PERSON"
    for kind, terms in IDENTIFIER_RULES:
        if _ends_with(words, terms):
            return kind
    if len(words) > 1 and words[-1] in _QUALIFIERS:
        for kind, terms in IDENTIFIER_RULES:  # phone_no is a phone, email_address an email
            if kind not in NAME_KINDS and _ends_with(words[:-1], terms):
                return kind
    return None


def _change_for_name(column: Column) -> tuple[str, str, str | None]:
    """(change, why, kind) for an unlabelled column, from its type and name."""
    kind_of_type = type_class(column.type)
    words = name_words(column.name)
    if kind_of_type == "binary":
        return REMOVED, BINARY, None
    if kind_of_type == "geo":
        return REMOVED, PLACE, None
    if kind_of_type == "time":
        return REMOVED, TIME_OF_DAY, None
    if kind_of_type == "boolean":
        return VALUE, "", None  # a yes or no holds no identifier, whatever its name
    if kind_of_type in ("date", "year"):
        return (BIRTH_YEAR if _ends_with(words, BIRTH_TERMS) else YEAR), "", None
    if _ends_with(words, ZIP_TERMS):
        return ZIP3, "", None
    kind = identifier_kind(column.name)
    if kind:
        return FAKE, "", kind
    if _ends_with(words, PICTURE_TERMS):
        return REMOVED, PICTURE, None
    if _ends_with(words, PLACE_TERMS):
        return REMOVED, PLACE, None
    if kind_of_type == "number":
        if _ends_with(words, BIRTH_YEAR_TERMS):
            return BIRTH_YEAR, "", None
        if "age" in words:  # age, age_years, age_at_admission
            return AGE, "", None
        if _ends_with(words, BIRTH_TERMS + DATE_TERMS):
            return WITHHELD, DATE_NUMBER, None  # such as 19310509 or seconds since 1970
    if kind_of_type == "ip":
        return FAKE, "", "IP"
    if kind_of_type == "mac":
        return FAKE, "", "DEVICE"
    if _ends_with(words, KEY_TERMS) or column.key or kind_of_type == "uuid":
        return FAKE, "", "UUID" if kind_of_type == "uuid" else "KEY"
    if kind_of_type == "interval" and (_ends_with(words, BIRTH_TERMS + DATE_TERMS) or "age" in words):
        return WITHHELD, DATE_INTERVAL, None  # such as the output of age(), exact to the day
    if kind_of_type in ("number", "interval"):
        return VALUE, "", None
    if _ends_with(words, BIRTH_TERMS + DATE_TERMS) or "age" in words:
        return WITHHELD, DATE_NUMBER, None
    return WITHHELD, TEXT, None


def _change_for_label(column: Column) -> tuple[str, str, str | None]:
    """(change, why, kind) for a column a config, dbt or policy-tag label marked personal."""
    kind_of_type = type_class(column.type)
    if kind_of_type in ("binary", "geo", "time"):
        return _change_for_name(column)
    if kind_of_type in ("date", "year"):
        # The DATE kind is how labels mark a date of birth.
        birth = column.kind == "DATE" or _ends_with(name_words(column.name), BIRTH_TERMS)
        return (BIRTH_YEAR if birth else YEAR), "", None
    if _ends_with(name_words(column.name), ZIP_TERMS):
        return ZIP3, "", None
    if column.kind == "ADDRESS":
        return REMOVED, PLACE, None
    if column.kind == "DATE":
        return WITHHELD, DATE_NUMBER, None
    return FAKE, "", column.kind


def json_key_change(name: str) -> tuple[str, str | None] | None:
    """What a JSON key named like an identifier column does to its value, or None to clean the
    value by span like any other text.

    The key's words decide as a column's name does, but a key has no type: a dob key keeps the
    year of its date, where a text column named dob is withheld. The action is fake, zip3,
    removed, birth_year, year or age; the cleaner gives age only to a number and cleans any
    other value of an age key by span.
    """
    words = name_words(name)
    if not words:
        return None
    kind = identifier_kind(name)
    if kind:
        return FAKE, kind
    if _ends_with(words, ZIP_TERMS):
        return ZIP3, None
    if _ends_with(words, PICTURE_TERMS) or _ends_with(words, PLACE_TERMS):
        return REMOVED, None
    if _ends_with(words, BIRTH_TERMS):
        return BIRTH_YEAR, None
    if "age" in words:
        return AGE, None
    if _ends_with(words, DATE_TERMS):
        return YEAR, None
    if _ends_with(words, KEY_TERMS):
        return FAKE, "KEY"
    return None


def classify(
    tables: list[Table],
    public: list[Label],
    *,
    clean_text: bool = False,
    fix: str = PHI_EXTRA,
    served: Iterable[Table] = (),
) -> None:
    """Give every column its PHI change.

    A labelled column keeps its kind, so stand-ins join where its tokens would; a label wins
    over ``public:``. A column listed under ``public:`` keeps its value. Columns joined by
    foreign keys share one kind, so a join between them still matches. With ``clean_text``,
    text, JSON and other binary columns pass through so this process can clean them.

    ``served`` are tables already served when a catalog reload classifies new columns: a new
    column joined to one of theirs takes its kind, and theirs never change.
    """
    for table in tables:
        for column in table.columns:
            column.change, column.why, column.hidden = "", "", ""
            listed_public = any(label.matches(table, column.name) for label in public)
            secret = (column.dynamic or not is_boolean_type(column.type)) and is_secret_name(column.name)
            if column.labelled in LABELS and column.kind:
                column.change, column.why, column.kind = _change_for_label(column)
            elif listed_public:
                column.labelled, column.change, column.kind = "public", PUBLIC, None
            elif secret:
                # Same list as normal mode: left out, not a stand-in. A token of a secret is useless.
                column.hidden = "name"
                column.change, column.why, column.kind = REMOVED, "the owner hid this column", None
            else:
                column.change, column.why, column.kind = _change_for_name(column)
                column.detected = "name" if column.change == FAKE else ""
            if column.change == WITHHELD and column.why == TEXT:
                if clean_text:
                    column.change, column.why = CLEAN, "text"
                else:
                    column.why = f"{TEXT}: {fix}"
            elif clean_text and column.change == REMOVED and column.why == BINARY:
                if _ends_with(name_words(column.name), PICTURE_TERMS):
                    column.why = PICTURE  # a photo stays removed: no checkpoint blob is named photo
                else:
                    column.change, column.why = CLEAN, "bytes"
    _share_key_kinds(tables, list(served))


def _share_key_kinds(tables: list[Table], served: list[Table]) -> None:
    # A token's kind is part of it, so both sides of a join need one kind. Each group of
    # columns linked by foreign keys takes the kind of the column the links end at (the
    # primary key), or of its first member by name when the links form a loop. A served
    # column's stand-ins already reached the agent, so a group with one takes its kind.
    fixed = {(ascii_lower(t.schema), ascii_lower(t.name), ascii_lower(c.name)): c for t in served for c in t.columns}
    columns = {**fixed, **{(ascii_lower(t.schema), ascii_lower(t.name), ascii_lower(c.name)): c for t in tables for c in t.columns}}
    group: dict[tuple, tuple] = {name: name for name in columns}

    def root(name: tuple) -> tuple:
        while group[name] != name:
            name = group[name]
        return name

    for name, column in columns.items():
        target = tuple(ascii_lower(p) for p in column.references) if column.references else None
        if target in columns and column.change == FAKE and columns[target].change == FAKE:
            group[root(name)] = root(target)
    members: dict[tuple, list[tuple]] = {}
    for name in columns:
        members.setdefault(root(name), []).append(name)
    for names in members.values():
        if len(names) < 2:
            continue
        ends = sorted(n for n in names if not columns[n].references) or sorted(names)
        kind = columns[next((n for n in [*ends, *sorted(names)] if n in fixed), ends[0])].kind
        for name in names:
            if columns[name].labelled not in LABELS and name not in fixed:
                columns[name].kind = kind


def number_columns(table: Table) -> list[Column]:
    """The number columns of a classified table that PHI mode would serve as stored."""
    return [c for c in table.columns if c.change == VALUE and type_class(c.type) == "number"]


def unjudged_numbers(table: Table) -> list[Column]:
    """The number columns a check can still judge: those served as stored, and those a catalog
    read withheld for too few values (withhold_few)."""
    return [c for c in table.columns if _unjudged(c) and type_class(c.type) == "number"]


def _unjudged(column: Column) -> bool:
    return column.change == VALUE or (column.change == WITHHELD and column.why == FEW_NUMBERS)


def judge_numbers(columns: list[Column], rows: list[tuple]) -> tuple[list[Column], list[Column]]:
    """The record numbers among ``columns``, and the measures whose values differ in nearly every row.

    ``rows`` is a sample of ``columns``, in their order. A column whose sample is whole numbers
    at least NEAR_UNIQUE different holds record numbers, unless its name marks a measure. One
    with a fraction in its sample is a measure, whatever its name. A column with no value in
    the sample shows nothing. No column is changed.
    """
    records, measures = [], []
    for index, column in enumerate(columns):
        values = [row[index] for row in rows if row[index] is not None]
        if not values or len(set(values)) < NEAR_UNIQUE * len(values):
            continue
        if is_measure(column) or not all(_whole(value) for value in values):
            measures.append(column)
        else:
            records.append(column)
    return records, measures


def is_measure(column: Column) -> bool:
    return _ends_with(name_words(column.name), MEASURE_TERMS)


def _whole(value) -> bool:
    """Whether a sampled number has no fraction. BigQuery's table data API gives numbers as text."""
    try:
        number = Decimal(value.strip() if isinstance(value, str) else value)
    except (InvalidOperation, TypeError, ValueError):
        return False
    return number.is_finite() and number == number.to_integral_value()


def apply_record_number(column: Column, kind: str) -> bool:
    """Give a number column still to judge the stand-ins of a record number; whether it did."""
    if kind != RECORD_NUMBER or not _unjudged(column) or type_class(column.type) != "number":
        return False
    column.change, column.why, column.kind = FAKE, "", RECORD_NUMBER
    return True


def withhold_few(columns: list[Column], rows: list[tuple]) -> list[Column]:
    """Withhold the columns whose sample holds 1 to MIN_NUMBER_VALUES - 1 values, all whole, and
    not named like a measure, and return them; serve again as stored one withheld so before once
    its sample holds MIN_NUMBER_VALUES values or a fraction.

    ``rows`` is a sample of ``columns``, in their order. A column named like a measure or holding
    a fraction is never a record number. A column with no value in the sample is left as it is:
    a sparse column's few values can fall outside a busy table's newest rows, or the pages a
    table without an integer key is sampled from, and serving it then would show them raw.
    """
    withheld = []
    for index, column in enumerate(columns):
        values = [row[index] for row in rows if row[index] is not None]
        if not values:
            continue
        if len(values) < MIN_NUMBER_VALUES and not is_measure(column) and all(_whole(v) for v in values):
            column.change, column.why = WITHHELD, FEW_NUMBERS
            withheld.append(column)
        elif column.change == WITHHELD and column.why == FEW_NUMBERS:
            column.change, column.why = VALUE, ""
    return withheld


def withhold_unread(columns: list[Column]) -> None:
    """Withhold the columns not named like a measure, from a table whose rows could not be read."""
    for column in columns:
        if not is_measure(column):
            column.change, column.why = WITHHELD, UNREAD_NUMBER


def record_number_warning(column: str) -> str:
    return (
        f"{column} comes back as made-up key stand-ins: its sampled values are whole numbers nearly all different, "
        "as a record number's are. List it under public: if it holds no identifier"
    )


def shared_number_warning(column: str, source: str) -> str:
    return (
        f"{column} comes back as made-up key stand-ins, as {source} does: a number column of the same name is "
        "taken to hold the same record numbers. List it under public: if it holds no identifier"
    )


def few_warning(column: str) -> str:
    return (
        f"{column} is withheld: its sampled rows hold fewer than {MIN_NUMBER_VALUES} values, too few to check that "
        "it is not a record number, so each catalog read checks it again; list it under public: to serve it"
    )


def unread_warning(table: str) -> str:
    return (
        f"{table}'s rows could not be read, so its number columns not named like a measure are withheld; "
        "list one under public: to serve it, or start with --rescan to read the table again"
    )


def measure_warning(column: str) -> str:
    return f"{column} is a measure served as stored, and its sampled values differ in nearly every row, so one value can single out one person"


def log_changes(tables: list[Table]) -> None:
    """One startup line per change, naming columns and never a value."""
    for change, text in (
        (FAKE, "made-up stand-ins"),
        (YEAR, "year, oldest grouped"),
        (BIRTH_YEAR, "birth year, oldest grouped"),
        (AGE, "age, over 89 grouped"),
        (ZIP3, "ZIP first 3 digits"),
        (REMOVED, "removed"),
        (WITHHELD, "withheld"),
        (CLEAN, "cleaned in process"),
    ):
        found = [
            f"{t.display_name}.{c.name}" + (f" ({c.kind})" if change == FAKE else "")
            for t in tables
            for c in t.columns
            if c.change == change
        ]
        if found:
            logger.info("PHI mode, %s: %s", text, ", ".join(found))
    for table in tables:
        for column in table.columns:
            if column.change == PUBLIC:
                logger.warning(
                    "PHI mode: %s.%s is listed under public:, so its values reach the agent unchanged; "
                    "make sure it holds no PHI",
                    table.display_name,
                    column.name,
                )


def birth_cutoff(today: datetime.date | None = None) -> int:
    """The latest year that is 90 or more years back: those years are shown as one group."""
    return (today or datetime.date.today()).year - (OLDEST_AGE + 1)


def describe(column: Column, cutoff: int) -> str:
    """What the agent receives for a column, in words."""
    if column.change == CLEAN:
        uses = "select, group by, count, test for NULL, or read a piece with substr in the outermost select list"
        if column.why == "bytes":
            return f"decoded as cleaned JSON when the row says msgpack, other bytes removed; {uses}"
        return f"cleaned after the query by a finder that can miss identifiers; {uses}"
    return {
        FAKE: f"made-up {column.kind} stand-in, not the real value",
        YEAR: f"year, returned as text: compare with a quoted year such as '2024'; {cutoff} or earlier shown as '{cutoff} or earlier'",
        BIRTH_YEAR: f"birth year, returned as text: compare with a quoted year such as '1980'; {cutoff} or earlier shown as '{cutoff} or earlier'",
        AGE: "age; over 89 shown as '90 or older'",
        ZIP3: "first 3 ZIP digits; 000 where that area has 20,000 people or fewer",
        REMOVED: f"removed: {column.why}",
        WITHHELD: f"withheld: {column.why}",
        VALUE: "value",
        PUBLIC: "value, listed under public: and served unchanged",
    }[column.change]


@lru_cache(maxsize=1)
def large_zip_areas() -> tuple[str, ...]:
    """3-digit ZIP areas that held more than 20,000 people in the 2020 Census.

    Any other prefix, including one the Census lists no people for, becomes 000.
    """
    lines = [line for line in ZIP_DATA.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    rows = [line.split(",") for line in lines[1:]]
    return tuple(prefix for prefix, people in rows if int(people) > SMALL_ZIP_AREA)


def _fn(name: str, *args: exp.Expression) -> exp.Expression:
    return exp.Anonymous(this=name, expressions=list(args))


def _cast(value: exp.Expression, to: str) -> exp.Expression:
    return exp.Cast(this=value, to=exp.DataType.build(to))


def _text(value: exp.Expression) -> exp.Expression:
    return _cast(value, "TEXT")


def year_of(value: exp.Expression, dialect: str = "") -> exp.Expression:
    if dialect == "sqlite":
        return _cast(_fn("strftime", exp.Literal.string("%Y"), value), "INT")
    return exp.Extract(this=exp.var("YEAR"), expression=value)


def _grouped(year: exp.Expression, cutoff: int) -> exp.Expression:
    return (
        exp.Case()
        .when(exp.LTE(this=year.copy(), expression=exp.Literal.number(cutoff)), exp.Literal.string(f"{cutoff} or earlier"))
        .else_(_text(_cast(year, "INT")))
    )


def zip3_of(value: exp.Expression, numeric: bool) -> exp.Expression:
    if numeric:
        # A ZIP kept as a number has lost its leading zeros, and a ZIP+4 kept as one number has
        # 9 digits. The clamp keeps the cast from failing, so no error message can quote a value.
        clamped = _fn("LEAST", _fn("GREATEST", value.copy(), exp.Literal.number(0)), exp.Literal.number(999_999_999))
        width = exp.Case().when(exp.GTE(this=value.copy(), expression=exp.Literal.number(100_000)), exp.Literal.number(9)).else_(exp.Literal.number(5))
        digits = _fn("LPAD", _text(_cast(clamped, "BIGINT")), width, exp.Literal.string("0"))
    else:
        digits = exp.Trim(this=_text(value.copy()))
    prefix = exp.Substring(this=digits, start=exp.Literal.number(1), length=exp.Literal.number(3))
    allowed = exp.In(this=prefix.copy(), expressions=[exp.Literal.string(p) for p in large_zip_areas()])
    return (
        exp.Case()
        .when(exp.Is(this=value.copy(), expression=exp.Null()), exp.Null())
        .when(allowed, prefix)
        .else_(exp.Literal.string("000"))
    )


def column_sql(column: Column, value: exp.Expression, cutoff: int, dialect: str = "") -> exp.Expression | None:
    """The changed value for a column that is not a stand-in; None when it is removed or withheld."""
    change = column.change
    if change in HIDDEN:
        return None
    if dialect == "sqlite" and change not in (PUBLIC, CLEAN) and type_class(column.type) in (
        "number", "year", "boolean", "interval",
    ):
        # A declared numeric type alone does not prevent a stored string.
        value = _fn("pseudogate_number", value)
    if change in (VALUE, PUBLIC, CLEAN):
        return value
    numeric = type_class(column.type) == "number"
    if type_class(column.type) == "year" and change in (YEAR, BIRTH_YEAR):
        return _grouped(value, cutoff)
    if change == YEAR:
        return _grouped(year_of(value, dialect), cutoff)
    if change == BIRTH_YEAR:
        year = _fn("LEAST", value, exp.Literal.number(9999)) if numeric else year_of(value, dialect)
        return _grouped(year, cutoff)
    if change == AGE:
        return (
            exp.Case()
            .when(exp.GT(this=value.copy(), expression=exp.Literal.number(OLDEST_AGE)), exp.Literal.string(f"{OLDEST_AGE + 1} or older"))
            .else_(_text(value))
        )
    if change == ZIP3:
        return zip3_of(value, numeric)
    raise ValueError(f"no SQL for change {change!r}")


@dataclass
class Mode:
    """PHI mode for one server run: its stand-in table and the clock years are grouped by."""

    fakes: Fakes
    today: Callable[[], datetime.date] = datetime.date.today
    fix: str = PHI_EXTRA  # how to install the phi extra, as the notice and list_tables word it

    trace_labels: bool = False

    def cutoff(self) -> int:
        return birth_cutoff(self.today())


# How an agent's SQL may use a column that holds stand-ins: select it, compare it with = or IN,
# join, group and count on it. Anything else could compute on the keyed token behind it, and
# that token must never leave the process in any form.
EQUALITY = (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ)
GROUPING = (exp.Tuple, exp.Rollup, exp.Cube, exp.GroupingSets, exp.Paren)
# Where a query whose output holds stand-ins may be read: as a table, as a CTE, as one part of
# a UNION, by IN or EXISTS, or as a named select item.
QUERY_READERS = (exp.From, exp.Join, exp.Lateral, exp.CTE, exp.SetOperation, exp.Exists)
ALLOWED_USES = (
    "It can be selected, compared with = or IN, joined on, grouped by and counted; "
    "nothing else is run on it."
)
# A cleaned text or JSON column (CLEAN) is raw in the database and only cleaned in this process
# once the rows come back, so SQL may not compute on it at all: a filter, sort, join or function
# would read the raw text, as LIKE '%name%' or CAST(substr(...) AS INT) would. It is tracked by
# the same name rules as a stand-in column, under this kind.
TEXT_KIND = "TEXT"
TEXT_USES = (
    "It can be selected, grouped by, counted and checked for NULL, and substr(column, start, length) "
    "as an item of the outermost select list reads a piece of its cleaned text; nothing else is run on it, "
    "because a filter, sort, join or function would read the text before it is cleaned."
)
# The same for a column a keyword search runs on, which is matched in this process.
TEXT_USES_SEARCH = (
    "It can be selected, grouped by, counted and checked for NULL, substr(column, start, length) as an item "
    "of the outermost select list reads a piece of its cleaned text, and a keyword search such as "
    "{name} ILIKE '%word%' in {places} is matched on its cleaned "
    "text; nothing else is run on it, because a filter, sort, join or function would read the text before "
    "it is cleaned."
)
# substr(text column, start, length) as an item of the outermost select list is a piece: the
# database returns the whole cell and this process cuts the piece from the cleaned text, so a
# long cell can be read past what one reply shows. Its alias holds this kind, which permits
# nothing but being selected: anything else would run on the whole raw cell.
PIECE_KIND = "PIECE"


@dataclass(frozen=True)
class Piece:
    """A piece of a cleaned text cell: the reply column ``name``, cut from 1-based ``start``."""

    name: str
    start: int
    length: int | None


# A keyword search on cleaned text: column ILIKE '%term%', LIKE, or the NOT form of either. Only
# this shape is accepted, because it can be matched in this process on the cleaned text; every
# other LIKE that reads cleaned text is refused with SEARCH_TERM. Other matchers, such as ~,
# SIMILAR TO and strpos, are not searches and stay refused as any function on the text is.
SEARCHES = (exp.Like, exp.ILike)
SEARCH_TERM = "search-term"


def search_places(has_filter: bool) -> str:
    """Where a keyword search may sit, as the text an agent reads names it: MySQL and MariaDB
    have no aggregate FILTER, so ``has_filter`` is False there."""
    return "WHERE, JOIN ON, CASE WHEN or an aggregate's FILTER" if has_filter else "WHERE, JOIN ON or CASE WHEN"


# A search sits in WHERE (an aggregate's FILTER holds one too), JOIN ON or a CASE WHEN condition,
# reached through these alone, so its value only chooses rows or a branch.
SEARCH_JOINERS = (exp.And, exp.Or, exp.Not, exp.Paren)


@dataclass(frozen=True)
class Search:
    """A keyword search on cleaned text, as in note ILIKE '%refund%'.

    ``column`` of ``table`` is the cleaned text column, ``name`` as the SQL spells it, and
    ``term`` the pattern's text between its two % signs. ``negated`` for NOT ILIKE and NOT LIKE
    (a NOT written before the column stays in the SQL), and ``ilike`` False for LIKE, which
    matches case as the database's LIKE does. ``node`` is the LIKE or ILIKE in the SQL tree,
    which the rewrite replaces with a test of the digests of the cells that match.
    """

    name: str
    table: Table
    column: Column
    term: str
    negated: bool
    ilike: bool
    node: exp.Expression | None = field(default=None, compare=False, repr=False)
    stand_in_tokens: tuple[str, ...] = field(default=(), repr=False)
    pattern: exp.Literal | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class TextRules:
    """How the checks below word and name a refusal: as PHI mode's, or as free-text cleaning's
    outside PHI mode, where every refusal they make gives the one reason ``reason``."""

    reason: str | None  # None keeps each check's own phi-... reason
    who: str  # what cleans the text
    kind: str  # what the column holds
    where: str  # where the checks apply, as in "COLUMNS() are not run in PHI mode"
    held: str  # what ORDER BY ALL would sort on
    # Folded names of the query's columns a keyword search runs on, which a refusal names as such.
    searchable: frozenset[str] = frozenset()
    # Whether the database has an aggregate's FILTER, where a search may sit: MySQL and MariaDB lack it.
    has_filter: bool = True

    def refused(self, reason: str, message: str) -> Refused:
        return Refused(self.reason or reason, message)

    @property
    def opening(self) -> str:
        """``where`` at the start of a sentence."""
        return self.where[0].upper() + self.where[1:]


PHI_TEXT = TextRules(None, "PHI mode", "text or JSON", "in PHI mode", "made-up stand-ins or text")
FREE_TEXT = TextRules(
    "free-text", "pseudogate", "text or JSON", "on tables with text that pseudogate cleans", "text that pseudogate cleans"
)


def check_query(
    tree: exp.Expression,
    sources: list,
    fakes: Fakes,
    words: SearchWords,
    dialect: str,
    searchable: Callable[[Table, Column], bool] = lambda table, column: False,
) -> tuple[list[tuple[exp.Literal, str]], list[exp.Substring], list[Search]]:
    """Refuse what PHI mode does not run, and find the stand-ins, text pieces and searches the agent's SQL names.

    ``sources`` pairs each table reference in the SQL with its catalog table. Returns each
    literal that names a stand-in with the keyed token it stands for: the caller writes the
    token into the SQL the database runs and keeps the stand-in in the SQL it logs. Also
    returns each substr that reads a piece of a cleaned text column, for cut_pieces, and each
    keyword search on one whose term ``words`` accepts or this run gave out as a stand-in.
    ``searchable`` tells which columns a search runs on, for the wording of a refusal.
    """
    rules = replace(
        PHI_TEXT,
        searchable=frozenset(
            ascii_lower(column.name) for _, table in sources for column in table.columns if searchable(table, column)
        ),
        has_filter=dialect != "mysql",
    )
    _refuse_shapes(tree, rules)
    _refuse_hidden(tree, sources)
    names: dict[str, set[str]] = {}
    for _, table in sources:
        for column in table.columns:
            if column.change == FAKE:
                names.setdefault(ascii_lower(column.name), set()).add(column.kind)
            elif column.change == CLEAN:
                names.setdefault(ascii_lower(column.name), set()).add(TEXT_KIND)
    swaps: dict[int, tuple[exp.Literal, str]] = {}
    pieces, searches = _check_reads(
        tree, sources, _identifier_names(tree, names, rules), fakes, swaps, rules,
        words, lambda column: column.change == CLEAN,
    )  # fmt: skip
    return list(swaps.values()), pieces, searches


class ScopedText(Protocol):
    """The same resolved reads used to check the SQL and select the outputs to clean."""

    def reads(self, column: exp.Column) -> bool: ...

    def outputs(self, query: exp.Expression) -> list[tuple[str, bool]]: ...

    def compares(self, join: exp.Join) -> bool: ...


def check_text(
    tree: exp.Expression,
    sources: list,
    words: SearchWords,
    searchable: Callable[[Table, Column], bool] = lambda table, column: False,
    *,
    dialect: str,
    cleaned: Callable[[Column], bool] = lambda column: column.clean_text and not column.kind,
    scoped: ScopedText | None = None,
) -> tuple[list[exp.Substring], list[Search]]:
    """Outside PHI mode, refuse SQL that computes on a column found to hold personal data inside
    text, and return each substr that reads a piece of one, for cut_pieces, and each keyword
    search on one whose term ``words`` accepts. ``searchable`` tells which columns a search runs
    on, for the wording of a refusal.

    Such a column is read raw and cleaned only once the rows come back, so the database may run
    on it only what reads none of its text, as for a cleaned text column in PHI mode: a filter,
    sort, join or function would work on the raw text, where cleaning never sees it. A query
    that reads no table with such a column is left alone.
    """
    names = {
        ascii_lower(column.name): {TEXT_KIND}
        for _, table in sources
        for column in table.columns
        if cleaned(column)
    }
    if not names and scoped is None:
        return [], []
    rules = replace(
        FREE_TEXT,
        searchable=frozenset(
            ascii_lower(column.name) for _, table in sources for column in table.columns if searchable(table, column)
        ),
        has_filter=dialect != "mysql",
    )
    _refuse_shapes(tree, rules, scoped=scoped is not None)
    return _check_reads(
        tree, sources, _identifier_names(tree, names, rules), None, {}, rules,
        words, cleaned, scoped,
    )  # fmt: skip


def _check_reads(
    tree: exp.Expression,
    sources: list,
    names: dict[str, set[str]],
    fakes: Fakes | None,
    swaps: dict,
    rules: TextRules,
    words: SearchWords,
    cleaned: Callable[[Column], bool],
    scoped: ScopedText | None = None,
) -> tuple[list[exp.Substring], list[Search]]:
    """Apply one policy to legacy name-based text and scoped native JSON reads."""
    if not names and scoped is None:
        return [], []
    every = {kind for kinds in names.values() for kind in kinds}

    def query_kinds(query: exp.Expression) -> set[str]:
        kinds = _query_kinds(query, names, every) if names else set()
        if scoped is not None and any(held for _, held in scoped.outputs(query)):
            kinds.add(TEXT_KIND)
        return kinds

    if names:
        _refuse_row_reads(tree, sources, names, rules)
    _refuse_text_joins(tree, names, rules, scoped)
    if TEXT_KIND in every or scoped is not None:
        _refuse_text_set_operations(tree, query_kinds, rules)
    if names:
        _refuse_text_fields(tree, sources, names, rules)
    found = _find_searches(tree, sources, names, rules, words, cleaned, fakes) if names else []
    searched = {id(_unwrap(node.this)) for node, _ in found}
    pieces: list[exp.Substring] = []
    for column in tree.find_all(exp.Column):
        if id(column) in searched or isinstance(column.this, exp.Star):
            continue
        kinds = names.get(ascii_lower(column.name), set())
        if scoped is not None and not (isinstance(column.parent, exp.Star) and column.arg_key == "except_"):
            if scoped.reads(column):
                kinds = kinds | {TEXT_KIND}
        if kinds:
            _check_use(column, kinds, fakes, swaps, pieces, rules)
    _check_query_readers(tree, query_kinds, rules)
    _check_orders(tree, names, every, rules, scoped)
    return pieces, [search for _, search in found]


def _refuse_shapes(tree: exp.Expression, rules: TextRules, *, scoped: bool = False) -> None:
    # Each of these renames or reaches columns by position or pattern, which the name-based
    # checks below cannot follow.
    for node in tree.walk():
        if isinstance(node, (exp.Columns, exp.PositionalColumn)):
            raise rules.refused(
                "phi-unsupported", f"COLUMNS() and #n positions are not run {rules.where}; name the columns instead."
            )
        if isinstance(node, exp.Pivot):
            raise rules.refused("phi-unsupported", f"PIVOT and UNPIVOT are not run {rules.where}.")
        if scoped and isinstance(node, (exp.Unnest, exp.Lateral)):
            raise rules.refused("phi-unsupported", "pseudogate cannot follow JSON through UNNEST or LATERAL.")
        if isinstance(node, exp.Star) and node.args.get("rename"):
            raise rules.refused("phi-unsupported", f"* RENAME is not run {rules.where}; name the columns with AS instead.")
        if isinstance(node, exp.TableAlias) and node.args.get("columns"):
            raise rules.refused(
                "phi-unsupported",
                f"Column alias lists such as t(a, b) are not run {rules.where}; name each column with AS.",
            )
        if isinstance(node, exp.Star) and not _star_in_place(node):
            raise rules.refused("phi-star", f"{rules.opening}, * is only accepted in a select list and in COUNT(*).")


def _star_in_place(star: exp.Star) -> bool:
    parent = star.parent
    if isinstance(parent, exp.Column):  # t.*
        parent = parent.parent
    return isinstance(parent, (exp.Select, exp.Count))


def first_named_column(
    tree: exp.Expression, sources: list, is_hidden: Callable[[Column], bool]
) -> Column | None:
    """The first column the SQL names that ``is_hidden`` picks, or None.

    Such columns are left out of the subquery, so the database would refuse the query anyway;
    a caller uses this to say why. A name another table or an alias also provides is not taken
    for the hidden one unless it is qualified.
    """
    by_reference: dict[tuple[str, str], Column] = {}
    by_name: dict[str, Column] = {}
    visible: set[str] = set()
    for node, table in sources:
        for column in table.columns:
            name = ascii_lower(column.name)
            if is_hidden(column):
                by_reference[(ascii_lower(node.alias_or_name), name)] = column
                by_name.setdefault(name, column)
            else:
                visible.add(name)
    if not by_name:
        return None
    visible |= {ascii_lower(alias.alias) for alias in tree.find_all(exp.Alias)}
    used = [(ascii_lower(c.table), ascii_lower(c.name)) for c in tree.find_all(exp.Column) if not isinstance(c.this, exp.Star)]
    for join in tree.find_all(exp.Join):
        used += [("", ascii_lower(identifier.name)) for identifier in join.args.get("using") or []]
    for qualifier, name in used:
        column = by_reference.get((qualifier, name)) if qualifier else None if name in visible else by_name.get(name)
        if column is not None:
            return column
    return None


def _refuse_hidden(tree: exp.Expression, sources: list) -> None:
    """Name the reason when the SQL reads a removed or withheld column."""
    column = first_named_column(tree, sources, lambda c: c.change in HIDDEN)
    if column is not None:
        raise Refused(
            "phi-hidden-column",
            f"{column.name} is {describe(column, 0).replace(':', ' in PHI mode:', 1)}. {HIDDEN_COLUMN_HINT}",
        )


def _identifier_names(tree: exp.Expression, names: dict[str, set[str]], rules: TextRules) -> dict[str, set[str]]:
    """Every name in the SQL that can hold stand-ins or text to clean, with their kinds.

    That is each stand-in or cleaned text column, which ``names`` holds on entry, and each name
    it takes further on: an alias of the bare column or of a subquery returning it, and the
    output name of a UNION whose parts put it at that position.
    """
    if not names:
        return names
    every = {kind for kinds in names.values() for kind in kinds}

    def add(name: str, kinds: set[str]) -> bool:
        known = names.setdefault(ascii_lower(name), set())
        if kinds <= known:
            return False
        known |= kinds
        return True

    changed = True
    while changed:
        changed = False
        for alias in tree.find_all(exp.Alias):
            kinds = _carries(alias.this, names, every)
            if kinds and add(alias.alias, kinds):
                changed = True
        for operation in tree.find_all(exp.SetOperation):
            parts = _parts(operation)
            if operation.args.get("by_name"):
                for part in parts:
                    for item in part.expressions if isinstance(part, exp.Select) else []:
                        kinds = _carries(_item(item), names, every)
                        if kinds and add(_output_name(item), kinds):
                            changed = True
                continue
            for position, kinds in enumerate(_part_kinds(parts, names, every, rules)):
                if not kinds:
                    continue
                first = parts[0]
                name = _output_name(first.expressions[position]) if isinstance(first, exp.Select) and position < len(first.expressions) else ""
                if not name:
                    raise rules.refused(
                        "phi-unsupported",
                        "Name each column of the first part of a UNION, INTERSECT or EXCEPT with AS, "
                        f"so {rules.who} can follow each column.",
                    )
                if add(name, kinds):
                    changed = True
    return names


def _item(item: exp.Expression) -> exp.Expression:
    return item.this if isinstance(item, exp.Alias) else item


def _output_name(item: exp.Expression) -> str:
    if isinstance(item, exp.Alias):
        return item.alias
    return item.name if isinstance(item, exp.Column) and not isinstance(item.this, exp.Star) else ""


def _unwrap(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _carries(node: exp.Expression, names: dict[str, set[str]], every: set[str]) -> set[str]:
    """The stand-in kinds an expression passes on unchanged, or an empty set."""
    node = _unwrap(node)
    if isinstance(node, exp.Column):
        if isinstance(node.this, exp.Star):
            return set(every)
        return set(names.get(ascii_lower(node.name), ()))
    if isinstance(node, exp.Star):
        return set(every)
    if isinstance(node, exp.Subquery):
        return _query_kinds(node.this, names, every)
    if isinstance(node, exp.Substring) and TEXT_KIND in _carries(node.this, names, every):
        return {PIECE_KIND}
    return set()


def _query_kinds(query: exp.Expression, names: dict[str, set[str]], every: set[str]) -> set[str]:
    query = _unwrap(query)
    if isinstance(query, exp.Subquery):
        return _query_kinds(query.this, names, every)
    if isinstance(query, exp.SetOperation):
        return _query_kinds(query.this, names, every) | _query_kinds(query.expression, names, every)
    if isinstance(query, exp.Select):
        kinds: set[str] = set()
        for item in query.expressions:
            kinds |= _carries(_item(item), names, every)
        return kinds
    return set()


def _parts(operation: exp.Expression) -> list[exp.Expression]:
    operation = _unwrap(operation)
    if isinstance(operation, exp.Subquery):
        return _parts(operation.this)
    if isinstance(operation, exp.SetOperation):
        return _parts(operation.this) + _parts(operation.expression)
    return [operation]


def _part_kinds(parts: list[exp.Expression], names: dict[str, set[str]], every: set[str], rules: TextRules) -> list[set[str]]:
    """For each output position of a set operation, the stand-in kinds any part puts there."""
    positions: list[set[str]] = []
    for part in parts:
        if not isinstance(part, exp.Select):
            if _query_kinds(part, names, every):
                raise rules.refused("phi-unsupported", f"{rules.who} cannot follow this UNION; name the columns of each part.")
            continue
        for position, item in enumerate(part.expressions):
            if isinstance(_item(item), exp.Star) or (isinstance(item, exp.Column) and isinstance(item.this, exp.Star)):
                raise rules.refused(
                    "phi-star",
                    f"{rules.opening}, name the columns in each part of a UNION, INTERSECT or EXCEPT instead of using *.",
                )
            while len(positions) <= position:
                positions.append(set())
            positions[position] |= _carries(_item(item), names, every)
    return positions


def _refuse_row_reads(tree: exp.Expression, sources: list, names: dict[str, set[str]], rules: TextRules) -> None:
    """Refuse a whole-row reference such as to_json(p), which would carry keyed tokens out inside a row."""
    relations = {ascii_lower(node.alias_or_name) for node, _ in sources}
    relations |= {ascii_lower(alias.name) for alias in tree.find_all(exp.TableAlias) if alias.name}
    columns = {ascii_lower(c.name) for _, table in sources for c in table.columns}
    columns |= {ascii_lower(alias.alias) for alias in tree.find_all(exp.Alias)} | set(names)
    for column in tree.find_all(exp.Column):
        name = ascii_lower(column.name)
        if not isinstance(column.this, exp.Star) and name in relations and name not in columns:
            raise rules.refused(
                "phi-whole-row", f"{column.name} reads whole rows, which are not run {rules.where}. Name the columns instead."
            )


def _refuse_text_joins(tree: exp.Expression, names: dict[str, set[str]], rules: TextRules, scoped: ScopedText | None) -> None:
    """Refuse USING on a cleaned text column, and NATURAL joins wherever one is read: both
    compare the raw text with the other side, which a CTE of typed values can supply."""
    text = {name for name, kinds in names.items() if TEXT_KIND in kinds}
    if not text and scoped is None:
        return
    for join in tree.find_all(exp.Join):
        if scoped is not None and scoped.compares(join):
            raise rules.refused("phi-text", "A join cannot compare JSON that pseudogate cleans. Join on another column with ON.")
        if text and str(join.args.get("method") or "").upper() == "NATURAL":
            raise rules.refused("phi-text", f"NATURAL joins are not run on tables with {rules.kind} that {rules.who} cleans; join with ON.")
        for identifier in join.args.get("using") or []:
            if ascii_lower(identifier.name) in text:
                _refuse_text(identifier.name, rules)


def _refuse_text_set_operations(tree: exp.Expression, query_kinds: Callable[[exp.Expression], set[str]], rules: TextRules) -> None:
    """Refuse a UNION, INTERSECT or EXCEPT that returns cleaned text, unless it is UNION ALL at
    the top of the query.

    UNION, INTERSECT and EXCEPT compare the rows of their parts, and a query above a UNION ALL
    can group or DISTINCT its rows; either compares the raw text with what another part
    returns, which can be a typed guess, so the count of rows tells whether the guess is the
    text. A UNION ALL at the top returns its rows unread.
    """
    top: set[int] = set()
    pending = [tree]
    while pending:
        node = _unwrap(pending.pop())
        if isinstance(node, exp.Subquery) and not node.alias:
            pending.append(node.this)
        elif isinstance(node, exp.Union) and not node.args.get("distinct"):
            top.add(id(node))
            pending += [node.this, node.expression]
    for operation in tree.find_all(exp.SetOperation):
        if id(operation) not in top and TEXT_KIND in query_kinds(operation):
            raise rules.refused(
                "phi-text",
                f"A UNION, INTERSECT or EXCEPT that returns {rules.kind} that {rules.who} cleans runs only as "
                "UNION ALL at the top of the query: comparing or grouping its rows would compare the raw text "
                "with the other parts. Send each input SELECT as a separate query, including any WITH clauses it needs. "
                "Apply the set operation locally to the complete cleaned results. "
                "Matches can differ from matches on stored values.",
            )


def _refuse_text_fields(tree: exp.Expression, sources: list, names: dict[str, set[str]], rules: TextRules) -> None:
    """Refuse reading a field of a cleaned text column, as in intake.name, v.intake.name or intake.*.

    sqlglot reads intake.name as a column named name qualified by intake, so the checks on a
    column's own name never see intake there, and the database would read the field from the
    raw value. The database reads intake as a table only when nothing stands before it and its
    own SELECT has a table or alias of that name with the next part among its columns;
    otherwise it falls back to a column's field, in that SELECT before any outer one, as
    v.intake.zip is the field zip of v's column intake. So a qualifier named like a cleaned
    column passes only as the first part, naming a catalog table in the column's own SELECT
    that has the next part. (A schema before a table's name is refused too, though rewrite.py
    drops one that matches an unaliased table's, so the database would find the table.) A
    subquery, CTE or table function with that name is refused rather than having its columns
    worked out, and a SELECT cannot hold two relations of one name; column alias lists are
    refused earlier, in _refuse_shapes.
    """
    text = {name for name, kinds in names.items() if TEXT_KIND in kinds}
    if not text:
        return
    scopes: dict[int, dict[str, set[str]]] = {}
    for node, table in sources:
        tables = scopes.setdefault(id(node.find_ancestor(exp.Select)), {})
        tables.setdefault(ascii_lower(node.alias_or_name), set()).update(ascii_lower(c.name) for c in table.columns)
    for column in tree.find_all(exp.Column):
        tables = scopes.get(id(column.find_ancestor(exp.Select)), {})
        parts = [column.name, column.table, column.db, column.catalog]
        for at, (inner, qualifier) in enumerate(zip(parts, parts[1:])):
            if not qualifier:
                break
            name = ascii_lower(qualifier)
            if name not in text:
                continue
            first = not any(parts[at + 2 :])
            known = tables.get(name)
            if not first or known is None or not (inner == "*" or ascii_lower(inner) in known):
                raise rules.refused(
                    "phi-text",
                    f"{qualifier} is {rules.kind} that {rules.who} cleans after the query runs, so SQL cannot read "
                    f"its fields. Select {qualifier} whole; it comes back as cleaned JSON. If {qualifier} is a "
                    "table or subquery, give it another alias in the FROM clause of the SELECT that reads it.",
                )


def text_refusal(name: str, rules: TextRules) -> Refused:
    """The refusal of SQL that reads the text of the cleaned text column ``name``."""
    places = search_places(rules.has_filter)
    uses = TEXT_USES_SEARCH.format(name=name, places=places) if ascii_lower(name) in rules.searchable else TEXT_USES
    return rules.refused("phi-text", f"{name} is {rules.kind} that {rules.who} cleans after the query runs. {uses}")


def _refuse_text(name: str, rules: TextRules) -> None:
    raise text_refusal(name, rules)


def _find_searches(
    tree: exp.Expression,
    sources: list,
    names: dict[str, set[str]],
    rules: TextRules,
    words: SearchWords,
    cleaned: Callable[[Column], bool],
    fakes: Fakes | None,
) -> list[tuple[exp.Expression, Search]]:
    """Each LIKE or ILIKE that reads cleaned text, with its search; refuse one that is not a search.

    A LIKE on a column that only shares its name with cleaned text, and resolves to a column that
    is not cleaned, is left to the checks every other use of the name goes through.
    """
    text = {name for name, kinds in names.items() if kinds & {TEXT_KIND, PIECE_KIND}}
    found = []
    for node in tree.find_all(*SEARCHES):
        named = next(
            (c for c in node.find_all(exp.Column) if not isinstance(c.this, exp.Star) and ascii_lower(c.name) in text),
            None,
        )
        if named is None:
            continue
        read = _read_column(named, sources)
        if read is not None and not cleaned(read[1]):
            continue
        if read is not None and not (is_text_type(read[1].type) and not is_nested_type(read[1].type)):
            # Before the shape checks, as no shape of search runs on it.
            kind = read[1].type
            held = "JSON" if is_json_type(kind) else "binary data" if type_class(kind) == "binary" else f"{kind} values"
            raise Refused(
                SEARCH_TERM,
                f"{named.name} holds {held}, which {rules.who} cleans after the query runs, and a search runs only on a "
                f"text column. Select {named.name} whole instead.",
            )
        found.append((node, _search(node, named.name, sources, rules, words, fakes)))
    return found


def _search(
    node: exp.Expression,
    name: str,
    sources: list,
    rules: TextRules,
    words: SearchWords,
    fakes: Fakes | None,
) -> Search:
    """The search ``node`` makes on the cleaned text column ``name``, or a refusal saying what to send.

    No refusal quotes the pattern: an agent may be probing whether a note holds a value it was told.
    """

    def refuse(problem: str) -> Refused:
        return Refused(
            SEARCH_TERM,
            f"{name} is text that {rules.who} cleans after the query runs. {problem} Send a search on it as "
            f"{name} ILIKE '%word%', or LIKE, NOT ILIKE or NOT LIKE, with one quoted pattern holding % at both ends "
            f"and no other wildcard, in {search_places(rules.has_filter)}.",
        )

    if isinstance(node.parent, exp.Escape):
        raise refuse("ESCAPE is not run with a search, as a search term holds no % or _ to escape.")
    column, pattern = _unwrap(node.this), _unwrap(node.expression)
    if not (isinstance(column, exp.Column) and ascii_lower(column.name) == ascii_lower(name)):
        if any(ascii_lower(c.name) == ascii_lower(name) for c in pattern.find_all(exp.Column)):
            raise refuse("A search takes the column on the left of ILIKE or LIKE and the pattern on the right.")
        if isinstance(column, exp.Collate):
            raise refuse("COLLATE is not run with a search.")
        raise refuse("A search reads the column itself, not a function, substr, cast or COLLATE of it.")
    if isinstance(pattern, (exp.Any, exp.All)):
        raise refuse(
            "ILIKE ANY, LIKE ANY and LIKE ALL are not run on it; write one search per term, joined by OR or AND."
        )
    if isinstance(pattern, exp.Collate):
        raise refuse("COLLATE is not run with a search.")
    if not (isinstance(pattern, exp.Literal) and pattern.is_string):
        raise refuse(
            "The pattern of a search is one plain quoted string, not built by ||, a function, BINARY or another cast, "
            "a subquery or a column."
        )
    if not _search_place(node):
        raise refuse(
            f"A search runs only in {search_places(rules.has_filter)}, joined to other conditions by "
            "AND, OR or NOT, and not in a select item, ORDER BY, GROUP BY or HAVING."
        )
    if not rules.has_filter and node.find_ancestor(exp.Filter) is not None:
        raise refuse(
            "MySQL and MariaDB have no aggregate FILTER: count with CASE WHEN instead, as "
            f"sum(CASE WHEN {name} ILIKE '%word%' THEN 1 ELSE 0 END)."
        )
    read = _read_column(column, sources)
    if read is None:
        raise refuse(
            "A search reads the column straight from its table in the same SELECT, by its own name or after that "
            "table's name or alias, not through a CTE, a subquery or another name given with AS."
        )
    table, catalog_column = read
    value = pattern.this
    term = value[1:-1]
    if len(value) < 2 or not value.startswith("%") or not value.endswith("%"):
        raise refuse("A search pattern needs % at both ends, as a search finds its term anywhere in the cleaned text.")
    # PHI mode's text holds stand-ins, never tokens, and its replies withhold anything shaped like
    # a token, a refusal included.
    if not term or "%" in term or ("_" in term and (fakes is not None or not TOKEN_PATTERN.fullmatch(term))):
        raise refuse(
            "A search pattern holds a term between its two % signs, with no % or _ inside it."
            if fakes is not None
            else "A search pattern holds a term between its two % signs, with no % inside it and _ only inside one "
            "whole token, such as EMAIL_0123456789abcdef."
        )
    stand_in_tokens = ()
    if fakes is not None:
        stand_in_tokens = tuple(sorted(fakes.shown_tokens_for(term)))
        if not stand_in_tokens and words.check(term) is not None:
            raise Refused(
                "phi-unknown-stand-in",
                f"The term of a search on {name} is neither 1 to 3 common English words nor one of the made-up "
                "stand-ins this server run has shown. Send a stand-in from an earlier result, or common words.",
            )
    elif (reason := words.check(term)) is not None:
        raise Refused(SEARCH_TERM, f"{name} is text that {rules.who} cleans after the query runs. {reason}")
    return Search(
        name, table, catalog_column, term, bool(node.args.get("negate")), isinstance(node, exp.ILike), node, stand_in_tokens,
        pattern,
    )


def _search_place(node: exp.Expression) -> bool:
    child, parent = node, node.parent
    while isinstance(parent, SEARCH_JOINERS):
        child, parent = parent, parent.parent
    return (
        isinstance(parent, exp.Where)
        or (isinstance(parent, exp.Join) and child is parent.args.get("on"))
        # CASE x WHEN search compares the search's value with x.
        or (isinstance(parent, exp.If) and child is parent.this and not (
            isinstance(parent.parent, exp.Case) and parent.parent.this is not None
        ))
    )  # fmt: skip


def _read_column(column: exp.Column, sources: list) -> tuple[Table, Column] | None:
    """The catalog table and column that ``column`` reads straight from a table of its own SELECT,
    or None, as read_source finds them."""
    read = read_source(column, sources)
    return None if read is None else read[1:]


def read_source(column: exp.Column, sources: list) -> tuple[exp.Table, Table, Column] | None:
    """The table of its own SELECT that ``column`` reads straight from, as the node in ``sources``
    and its catalog table, with the catalog column; or None.

    A qualified name must name one catalog table of that SELECT. A bare name must be a column of
    exactly one, with nothing else read there, such as a subquery or CTE, that could give the name
    another meaning, and no select item of that name, which DuckDB lets a filter read.
    """
    select = column.find_ancestor(exp.Select)
    if select is None or column.args.get("db") or column.args.get("catalog"):
        return None
    name = ascii_lower(column.name)
    here = [(node, table) for node, table in sources if node.find_ancestor(exp.Select) is select]
    if column.table:
        qualifier = ascii_lower(column.table)
        matches = [(node, table) for node, table in here if ascii_lower(node.alias_or_name) == qualifier]
    else:
        catalog_nodes = {id(node) for node, _ in here}
        from_ = select.args.get("from_")
        relations = ([from_.this] if from_ else []) + [join.this for join in select.args.get("joins") or []]
        if select.args.get("laterals") or any(id(relation) not in catalog_nodes for relation in relations):
            return None
        matches = [(node, table) for node, table in here if any(ascii_lower(c.name) == name for c in table.columns)]
    if len(matches) != 1:
        return None
    for item in select.expressions:
        if isinstance(item, exp.Alias) and ascii_lower(item.alias) == name:
            inner = _unwrap(item.this)
            if not (isinstance(inner, exp.Column) and ascii_lower(inner.name) == name):
                return None
    [(node, table)] = matches
    found = next((c for c in table.columns if ascii_lower(c.name) == name), None)
    return None if found is None else (node, table, found)


def _check_use(
    column: exp.Column, kinds: set[str], fakes: Fakes | None, swaps: dict, pieces: list, rules: TextRules
) -> None:
    child, node = column, column.parent
    while isinstance(node, exp.Paren):
        child, node = node, node.parent
    if isinstance(node, exp.Select) and any(child is item for item in node.expressions):
        return
    if isinstance(node, exp.Alias) and isinstance(node.parent, (exp.Select, exp.Star)):
        return
    if TEXT_KIND in kinds or PIECE_KIND in kinds:
        _check_text_use(column, child, node, kinds, pieces, rules)
        return
    if isinstance(node, EQUALITY):
        _check_other(node.expression if child is node.this else node.this, column, kinds, fakes, swaps)
        return
    if isinstance(node, exp.In) and child is not node.args.get("query"):
        if node.args.get("unnest") is not None or node.args.get("field") is not None:
            _refuse_use(column)
        for other in [node.this, *node.expressions]:
            if other is not child:
                _check_other(other, column, kinds, fakes, swaps)
        return
    if isinstance(node, exp.Is) and child is node.this and isinstance(node.expression, exp.Null):
        return
    if isinstance(node, exp.Count) and child is node.this:
        return
    if isinstance(node, exp.Window) and any(child is item for item in node.args.get("partition_by") or []):
        return
    while isinstance(node, GROUPING):
        child, node = node, node.parent
    if isinstance(node, exp.Group):
        return
    if isinstance(node, exp.Distinct) and isinstance(node.parent, (exp.Select, exp.Count)):
        return
    if isinstance(node, exp.Ordered):
        raise Refused(
            "phi-order",
            f"{column.name} holds made-up stand-ins in PHI mode, so it cannot be sorted. Sort by another column.",
        )
    _refuse_use(column)


def _check_text_use(
    column: exp.Column, child: exp.Expression, node: exp.Expression, kinds: set[str], pieces: list, rules: TextRules
) -> None:
    """Uses of a cleaned text column that read nothing of its text: IS NULL, COUNT, GROUP BY,
    DISTINCT and PARTITION BY; and a piece, which is cut from the cleaned text after the query."""
    if isinstance(node, exp.Substring) and child is node.this and TEXT_KIND in kinds:
        _check_piece(column, node, rules)
        pieces.append(node)
        return
    if PIECE_KIND in kinds:
        raise rules.refused(
            "phi-text",
            f"{column.name} is a piece of {rules.kind} that {rules.who} cuts after the query runs, so it can only be selected.",
        )
    if isinstance(node, exp.Is) and child is node.this and isinstance(node.expression, exp.Null):
        return
    if isinstance(node, exp.Count) and child is node.this:
        return
    if isinstance(node, exp.Window) and any(child is item for item in node.args.get("partition_by") or []):
        return
    while isinstance(node, GROUPING):
        child, node = node, node.parent
    if isinstance(node, exp.Group):
        return
    if isinstance(node, exp.Distinct) and isinstance(node.parent, (exp.Select, exp.Count)):
        return
    if isinstance(node, exp.Ordered):
        raise rules.refused(
            "phi-order",
            f"{column.name} is {rules.kind} that {rules.who} cleans after the query runs, so it cannot be sorted. "
            "Sort by another column.",
        )
    _refuse_text(column.name, rules)


def _check_piece(column: exp.Column, node: exp.Substring, rules: TextRules) -> None:
    """Refuse a substr on cleaned text that cannot be cut after the query runs."""
    name = column.sql()
    item = node.parent if isinstance(node.parent, exp.Alias) else node
    select = item.parent
    if not (isinstance(select, exp.Select) and select.parent is None and any(item is e for e in select.expressions)):
        raise rules.refused(
            "phi-text",
            f"{name} is {rules.kind} that {rules.who} cleans after the query runs, so substr on it runs only as an "
            f"item of the outermost select list, as in SELECT substr({name}, 198, 200) FROM ...; "
            f"{rules.who} then cuts that piece from the cleaned text.",
        )
    if _piece_bounds(node) is None:
        raise rules.refused(
            "phi-text",
            f"Read a piece of {name} with whole numbers: substr({name}, start, length), with start counting from 1.",
        )
    group = select.args.get("group")
    grouped_by_place = group is not None and (
        group.args.get("all") or any(isinstance(g, exp.Literal) and not g.is_string for g in group.expressions)
    )
    if select.args.get("distinct") or grouped_by_place:
        raise rules.refused(
            "phi-text",
            f"A piece of {name} is cut after the query runs, so it cannot be used with DISTINCT, GROUP BY ALL "
            f"or GROUP BY a position; group by {name} itself.",
        )
    if any(isinstance(_item(e), exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)) for e in select.expressions):
        raise rules.refused("phi-text", f"Name each column beside a piece of {name}; * is not run with substr on text.")


def _piece_bounds(node: exp.Substring) -> tuple[int, int | None] | None:
    start, length = node.args.get("start"), node.args.get("length")

    def whole(value) -> int | None:
        if isinstance(value, exp.Literal) and not value.is_string and value.this.isdigit():
            return int(value.this)
        return None

    first = whole(start)
    count = whole(length) if length is not None else None
    if first is None or first < 1 or (length is not None and count is None):
        return None
    return first, count


def cut_pieces(tree: exp.Expression, pieces: list[exp.Substring]) -> tuple[Piece | None, ...] | None:
    """Replace each piece with its whole column in the SQL the database runs, and return the
    piece to cut at each output position, or None when the query reads no piece.

    check_query has made sure every piece is an item of the outermost select list, which has no
    star, so the reply's columns line up with its items.
    """
    if not pieces:
        return None
    chosen = {id(node) for node in pieces}
    cut: list[Piece | None] = []
    for item in tree.expressions:
        node = item.this if isinstance(item, exp.Alias) else item
        if id(node) not in chosen:
            cut.append(None)
            continue
        start, length = _piece_bounds(node)
        column = _unwrap(node.this)
        if isinstance(item, exp.Alias):
            name = item.alias
            node.replace(column.copy())
        else:
            name = f"substr({column.sql()}, {start}" + (f", {length})" if length is not None else ")")
            node.replace(exp.alias_(column.copy(), name, quoted=True))
        cut.append(Piece(name, start, length))
    return tuple(cut)


def _refuse_use(column: exp.Column) -> None:
    raise Refused("phi-expression", f"{column.name} holds made-up stand-ins in PHI mode. {ALLOWED_USES}")


def _check_other(other: exp.Expression, column: exp.Column, kinds: set[str], fakes: Fakes, swaps: dict) -> None:
    """The other side of an = or IN with a stand-in column: a column, a subquery, NULL or a stand-in."""
    other = _unwrap(other)
    if isinstance(other, (exp.Column, exp.Subquery, exp.Null)):
        return
    if isinstance(other, exp.Literal):
        if id(other) in swaps:
            return
        for kind in sorted(kinds):
            token = fakes.token_for(kind, other.this)
            if token is not None:
                swaps[id(other)] = (other, token)
                return
        # The literal is not echoed: an agent could have been told a real value.
        raise Refused(
            "phi-unknown-stand-in",
            f"{column.name} is compared with a value that is not one of its stand-ins in this server run. "
            "Compare it with a stand-in from an earlier result, or join on it.",
        )
    _refuse_use(column)


def _check_query_readers(tree: exp.Expression, query_kinds: Callable[[exp.Expression], set[str]], rules: TextRules) -> None:
    """Refuse a subquery whose protected result would be computed on, as in ARRAY(SELECT ...)."""
    for query in tree.find_all(exp.Select, exp.SetOperation):
        if query is tree:
            continue
        child, node = query, query.parent
        while isinstance(node, (exp.Subquery, exp.Paren)):
            child, node = node, node.parent
        if isinstance(node, QUERY_READERS):
            continue
        if isinstance(node, exp.Alias) and isinstance(node.parent, exp.Select):
            continue
        if not (kinds := query_kinds(query)):
            continue
        if TEXT_KIND in kinds:
            raise rules.refused(
                "phi-subquery",
                f"A subquery that returns {rules.kind} that {rules.who} cleans can only be read as a table, by EXISTS, "
                "or selected under a name given with AS.",
            )
        if isinstance(node, exp.In) and child is node.args.get("query"):
            continue
        if isinstance(node, EQUALITY):
            other = _unwrap(node.expression if child is node.this else node.this)
            if isinstance(other, (exp.Column, exp.Subquery, exp.Null)):
                continue
        raise Refused(
            "phi-subquery",
            "A subquery that returns made-up stand-ins can only be read as a table, by IN or EXISTS, "
            "compared with =, or selected under a name given with AS.",
        )


def _check_orders(
    tree: exp.Expression, names: dict[str, set[str]], every: set[str], rules: TextRules, scoped: ScopedText | None,
) -> None:
    """Refuse ORDER BY 2 and ORDER BY ALL when they would sort on protected values."""
    for order in tree.find_all(exp.Order):
        query = order.parent
        outputs = scoped.outputs(query) if scoped is not None and isinstance(query, exp.Query) else []
        parts = _parts(query) if isinstance(query, exp.SetOperation) else [query]
        for ordered in order.expressions:
            key = _unwrap(ordered.this) if scoped is not None else ordered.this
            if isinstance(key, exp.Var) and key.name.upper() == "ALL":
                if any(held for _, held in outputs) or any(_query_kinds(part, names, every) for part in parts):
                    raise rules.refused("phi-order", f"ORDER BY ALL would sort on {rules.held}; sort by named columns.")
            elif isinstance(key, exp.Literal) and not key.is_string and key.this.isdigit():
                position = int(key.this) - 1
                if 0 <= position < len(outputs) and outputs[position][1]:
                    raise rules.refused("phi-order", f"Output column {key.this} holds JSON that {rules.who} cleans, so it cannot be sorted.")
                if not names:
                    continue
                for part in parts:
                    items = part.expressions if isinstance(part, exp.Select) else []
                    kinds = _carries(_item(items[position]), names, every) if 0 <= position < len(items) else set()
                    if kinds:
                        text = TEXT_KIND in kinds or PIECE_KIND in kinds
                        held = f"{rules.kind} that {rules.who} cleans after the query runs" if text else "made-up stand-ins"
                        raise rules.refused("phi-order", f"Output column {key.this} holds {held}, so it cannot be sorted.")
                    if any(isinstance(_item(i), exp.Star) or (isinstance(i, exp.Column) and isinstance(i.this, exp.Star)) for i in items):
                        raise rules.refused(
                            "phi-order", f"ORDER BY a position is not run with * {rules.where}; sort by a named column."
                        )
            elif outputs and isinstance(query, exp.SetOperation) and (not isinstance(key, exp.Column) or key.table):
                raise rules.refused("phi-order", "Sort UNION results by an output name or position.")
