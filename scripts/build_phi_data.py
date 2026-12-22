"""Rebuild the public data files PHI mode reads, from the US Census Bureau's own files.

    python scripts/build_phi_data.py

It writes four files into src/pseudogate/data:

- zip3_2020.csv: the 2020 Census population of each 3-digit ZIP area, summed from the
  ZIP Code Tabulation Areas (ZCTAs) of the 2020 Demographic and Housing Characteristics
  File. PHI mode keeps a ZIP code's first 3 digits only where that area holds more than
  20,000 people (45 CFR 164.514(b)(2)(i)(B); HHS de-identification guidance, question 3.1).
- first_names.txt and last_names.txt: the first names and the 5,000 most common surnames
  from the 1990 Census name frequency lists, which PHI mode draws made-up names from.
- three_letter_names.txt: every first name and surname of three letters in those lists. PHI
  mode's text cleaner keeps a cell of three letters in one case, such as USD or SFO, as a
  code unless it is one of these names, such as BOB or LEE.

The Census data API needs a key, so this reads the published files instead. Only the
geography file of the national DHC archive is fetched, with HTTP range requests, because
its header carries each area's total population (POP100); the full archive is 2.3 GB.
Python's standard library is enough; where Python has no certificate store, point
SSL_CERT_FILE at one.
"""

from __future__ import annotations

import collections
import datetime
import functools
import hashlib
import io
import urllib.request
import zipfile
from pathlib import Path

DHC_ZIP = (
    "https://www2.census.gov/programs-surveys/decennial/2020/data/"
    "demographic-and-housing-characteristics-file/National/us2020.dhc.zip"
)
DHC_GEO_MEMBER = "usgeo2020.dhc"
NAMES_1990 = "https://www2.census.gov/topics/genealogy/1990surnames/"
FIRST_NAME_FILES = ("dist.female.first", "dist.male.first")
LAST_NAME_FILE = "dist.all.last"
LAST_NAMES_KEPT = 5_000
# Each name file: its name, the lists it reads, how many names it keeps from the top of each
# list (None for all), the length of name it keeps (None for any) and what it holds.
NAME_FILES = (
    ("first_names.txt", FIRST_NAME_FILES, None, None, "Names PHI mode draws made-up stand-ins from: every first name"),
    (
        "last_names.txt", (LAST_NAME_FILE,), LAST_NAMES_KEPT, None,
        f"Names PHI mode draws made-up stand-ins from: the {LAST_NAMES_KEPT:,} most common surnames",
    ),
    (
        "three_letter_names.txt", FIRST_NAME_FILES + (LAST_NAME_FILE,), None, 3,
        "Names PHI mode's text cleaner does not keep as a code: every first name and surname of three letters",
    ),
)
# The census.gov servers turn away requests without a browser-like user agent.
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; pseudogate-data-build)"}
OUT = Path(__file__).resolve().parent.parent / "src" / "pseudogate" / "data"
ZCTA_SUMMARY_LEVEL = "860"


class _HttpFile(io.RawIOBase):
    """A remote file read with HTTP range requests, so zipfile can pick one member out."""

    def __init__(self, url: str):
        self.url = url
        request = urllib.request.Request(url, method="HEAD", headers=HEADERS)
        with urllib.request.urlopen(request) as reply:
            self.size = int(reply.headers["Content-Length"])
        self.position = 0

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = 0) -> int:
        base = {0: 0, 1: self.position, 2: self.size}[whence]
        self.position = base + offset
        return self.position

    def readinto(self, buffer) -> int:
        if self.position >= self.size or not len(buffer):
            return 0
        end = min(self.position + len(buffer), self.size) - 1
        request = urllib.request.Request(self.url, headers={**HEADERS, "Range": f"bytes={self.position}-{end}"})
        with urllib.request.urlopen(request) as reply:
            data = reply.read()
        buffer[: len(data)] = data
        self.position += len(data)
        return len(data)


@functools.lru_cache(maxsize=None)
def _download(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS)) as reply:
        return reply.read()


def zip3_populations() -> tuple[dict[str, int], str]:
    archive = zipfile.ZipFile(io.BufferedReader(_HttpFile(DHC_ZIP), buffer_size=8 << 20))
    digest = hashlib.sha256()
    totals: dict[str, int] = collections.defaultdict(int)
    with archive.open(DHC_GEO_MEMBER) as raw:
        for line in raw:
            digest.update(line)
            fields = line.decode("latin-1").rstrip("\r\n").split("|")
            if fields[2] != ZCTA_SUMMARY_LEVEL:
                continue
            # Counted from the end, the header's last fields are ZCTA, SDELM, SDSEC, SDUNI, PUMA,
            # AREALAND, AREAWATR, BASENAME, NAME, FUNCSTAT, GCUNI, POP100, HU100, INTPTLAT,
            # INTPTLON, LSADC, PARTFLAG and UGA (2020 Census DHC technical documentation).
            zcta, population = fields[-18], int(fields[-7])
            if not (len(zcta) == 5 and zcta.isdigit()):
                raise ValueError(f"unexpected ZCTA field {zcta!r}; the file layout may have changed")
            totals[zcta[:3]] += population
    return dict(sorted(totals.items())), digest.hexdigest()


def _title(name: str) -> str:
    name = name.capitalize()
    return "Mc" + name[2:].capitalize() if name.startswith("Mc") and len(name) > 2 else name


def name_list(files: tuple[str, ...], keep: int | None) -> tuple[list[str], dict[str, str]]:
    names: list[str] = []
    digests = {}
    for file in files:
        data = _download(NAMES_1990 + file)
        digests[file] = hashlib.sha256(data).hexdigest()
        rows = [line.split()[0] for line in data.decode("ascii").splitlines() if line.strip()]
        names += [_title(n) for n in rows[:keep]]
    return sorted(set(names)), digests


def write_names(file_name: str, files: tuple[str, ...], keep: int | None, length: int | None, what: str, today: str) -> None:
    names, digests = name_list(files, keep)
    if length is not None:
        names = [name for name in names if len(name) == length]
    header = [
        f"# {what} in the 1990 Census name frequency lists.",
        f"# Source: US Census Bureau, {', '.join(NAMES_1990 + f for f in files)}",
        f"# Read {today}; SHA-256: " + ", ".join(f"{f} {d}" for f, d in digests.items()),
        "# Rebuild with: python scripts/build_phi_data.py",
    ]
    (OUT / file_name).write_text("\n".join(header + names) + "\n", encoding="utf-8")


def main() -> None:
    today = datetime.date.today().isoformat()
    populations, geo_digest = zip3_populations()
    lines = [
        "# Population of each 3-digit ZIP area, summed over its 2020 ZIP Code Tabulation Areas.",
        f"# Source: US Census Bureau, 2020 Census Demographic and Housing Characteristics File,",
        f"# national geography file {DHC_GEO_MEMBER} (POP100 of summary level 860) in {DHC_ZIP}",
        f"# Read {today}; SHA-256 of {DHC_GEO_MEMBER}: {geo_digest}",
        "# Rebuild with: python scripts/build_phi_data.py",
        "zip3,population",
    ] + [f"{prefix},{count}" for prefix, count in populations.items()]
    (OUT / "zip3_2020.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    for name_file in NAME_FILES:
        write_names(*name_file, today)
    small = [p for p, n in populations.items() if n <= 20_000]
    print(f"{len(populations)} 3-digit ZIP areas, {len(small)} with 20,000 people or fewer: {', '.join(small)}")


if __name__ == "__main__":
    main()
