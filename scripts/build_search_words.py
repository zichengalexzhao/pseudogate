"""Rebuild the word lists a keyword search on cleaned text reads, from their publishers' files.

    python scripts/build_search_words.py --ssa-names names.zip

It writes three files into src/pseudogate/data:

- search_words.txt: every lower-case word of letters in SCOWL size 50, American and the
  spellings all English variants share, inflections included. A search term's words must be
  on it, and the mask hides every word that is not. SCOWL's own count is 80,902 lower-case
  words; the 19,290 possessives among them (refund's) are left out, as a word here is a run
  of letters and an apostrophe ends it.
- scowl_copyright.txt: SCOWL's copyright and permission notice, copied whole, as its terms
  ask of every copy.
- popular_first_names.txt: every name among the 1,000 the US Social Security Administration
  counted most often for boys or for girls in any year from 1920 on, in its national baby name
  data. On a server that finds no names in text, a word on it or on the Census lists
  build_phi_data.py writes is not searched, except the few entries pseudogate.search lists in
  NOT_NAMES as not names given to people, such as the placeholder Unknown.

ssa.gov turns away scripted downloads, so download names.zip from
https://www.ssa.gov/oact/babynames/limits.html ("National data") in a browser and pass its
path. The SCOWL release comes from SourceForge, and the script stops when its SHA-256 is not
the release's. Python's standard library is enough; where Python has no certificate store,
point SSL_CERT_FILE at one.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import hashlib
import io
import re
import tarfile
import urllib.request
import zipfile
from pathlib import Path

SCOWL_VERSION = "2020.12.07"
SCOWL_URL = f"https://downloads.sourceforge.net/project/wordlist/SCOWL/{SCOWL_VERSION}/scowl-{SCOWL_VERSION}.tar.gz"
SCOWL_SHA256 = "5587667caa20c4891390c2d42dbb4d5c4c3f41bee77af1457ece3ba23fb859cc"
# SCOWL's size 50 is every list numbered 50 or lower. "english" holds the words every spelling
# variant shares and "american" the American spellings, such as color.
SCOWL_LISTS = tuple(
    f"final/{variant}-words.{size}" for variant in ("english", "american") for size in (10, 20, 35, 40, 50)
)
SSA_PAGE = "https://www.ssa.gov/oact/babynames/limits.html"
SSA_TOP = 1_000
# Names of people alive today: one born earlier would be over 105. Earlier years add names that
# have gone out of use and are common words, such as Admiral, Captain and Doctor.
SSA_FIRST_YEAR = 1920
# A word is a run of letters, as pseudogate.search reads one.
LETTERS = re.compile(r"[^\W\d_]+")
# SourceForge answers a browser-like user agent with a download page instead of the file.
HEADERS = {"User-Agent": "pseudogate-data-build"}
OUT = Path(__file__).resolve().parent.parent / "src" / "pseudogate" / "data"


def scowl_archive() -> tarfile.TarFile:
    with urllib.request.urlopen(urllib.request.Request(SCOWL_URL, headers=HEADERS)) as reply:
        data = reply.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != SCOWL_SHA256:
        raise SystemExit(f"{SCOWL_URL} has SHA-256 {digest}, not the {SCOWL_VERSION} release's {SCOWL_SHA256}")
    return tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")


def scowl_words(archive: tarfile.TarFile) -> list[str]:
    words: set[str] = set()
    for name in SCOWL_LISTS:
        member = archive.extractfile(f"scowl-{SCOWL_VERSION}/{name}")
        # SCOWL's lists are Latin-1, for words such as café.
        for word in member.read().decode("latin-1").split():
            if word == word.lower() and LETTERS.fullmatch(word):
                words.add(word)
    return sorted(words)


def popular_first_names(path: Path) -> list[str]:
    names: set[str] = set()
    with zipfile.ZipFile(path) as archive:
        for member in sorted(archive.namelist()):
            year = re.fullmatch(r"yob(\d{4})\.txt", member)
            if not year or int(year.group(1)) < SSA_FIRST_YEAR:
                continue
            counts: dict[str, list[tuple[int, str]]] = collections.defaultdict(list)
            for line in archive.read(member).decode("ascii").splitlines():
                if line.strip():
                    name, sex, count = line.split(",")
                    counts[sex].append((int(count), name))
            for ranked in counts.values():
                # SSA ranks ties alphabetically, as its files are sorted.
                ranked.sort(key=lambda row: (-row[0], row[1]))
                names.update(name for _, name in ranked[:SSA_TOP])
    if not names:
        raise SystemExit(f"{path} holds no yobYYYY.txt files; download National data from {SSA_PAGE}")
    return sorted(names)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ssa-names", type=Path, required=True, help=f"names.zip, National data from {SSA_PAGE}")
    args = parser.parse_args()
    today = datetime.date.today().isoformat()

    archive = scowl_archive()
    words = scowl_words(archive)
    notice = archive.extractfile(f"scowl-{SCOWL_VERSION}/Copyright").read()
    (OUT / "scowl_copyright.txt").write_bytes(notice)
    header = [
        "# Words a keyword search on cleaned text may match: every lower-case word of letters in SCOWL size 50,",
        "# American and shared English spellings, with inflections.",
        f"# Source: SCOWL {SCOWL_VERSION} by Kevin Atkinson and others, http://wordlist.aspell.net/, {SCOWL_URL}: "
        + ", ".join(SCOWL_LISTS),
        f"# Read {today}; SHA-256: scowl-{SCOWL_VERSION}.tar.gz {SCOWL_SHA256}",
        "# SCOWL's copyright and permission notice is scowl_copyright.txt, beside this file.",
        "# Rebuild with: python scripts/build_search_words.py --ssa-names names.zip",
    ]
    (OUT / "search_words.txt").write_text("\n".join(header + words) + "\n", encoding="utf-8")

    names = popular_first_names(args.ssa_names)
    ssa_digest = hashlib.sha256(args.ssa_names.read_bytes()).hexdigest()
    header = [
        f"# First names a keyword search refuses on a server that finds no names, less search.py's NOT_NAMES: every name among the {SSA_TOP:,} most given",
        f"# to boys or to girls in any year from {SSA_FIRST_YEAR} on, in the Social Security Administration's national baby name data.",
        f"# Source: US Social Security Administration, National data (names.zip) at {SSA_PAGE}",
        f"# Read {today}; SHA-256: names.zip {ssa_digest}",
        "# Rebuild with: python scripts/build_search_words.py --ssa-names names.zip",
    ]
    (OUT / "popular_first_names.txt").write_text("\n".join(header + names) + "\n", encoding="utf-8")
    print(f"{len(words):,} search words; {len(names):,} popular first names")


if __name__ == "__main__":
    main()
