# Frozen operational coverage

Run `uv run --extra phi python -m bench.phi.operational` for an additional
default-policy check. The synthetic manifest predates the tool label changes.
It fixes both generator digests, the attribution implementation, all fixture
keys and task paths. Every family must satisfy `20 * lost < operational` at
the original parsed paths, separately on 200 and 50 traces. The denominators
are 33,650 / 8,749 LangChain, 61,850 / 16,081 LangGraph, 33,200 / 7,968
Langfuse and 754 / 190 clinical note metadata characters. Note bodies, binary
payloads and unclassified text are outside this operational measure.

The extra CI run uses traces alone, so seeded stand-ins may differ from a run
that first processes health records. It checks row order and count, exact
planted identifiers, and link splits, raw replacements and collisions.
It leaves the original historical and narrower measurements in place.
The two samples use the same generator. Neither this check nor the separate
mixed-sensitive retry test demonstrates independent population recall or the
absence of partial disclosures.

## Inspection evidence

For each seed the runner opens two PHI gateways with the same seeded fake
generator. It reads each table once in monitor mode and again with owner
blocking enabled. A fresh audit entry captures each live inspection status
before stand-in provenance is lost on the wire. The CI report gives the
family and table, status of the full projection, actual withholding and
control counts. The run checks that the requested policy was activated. Missing statuses,
mode mismatches and flagged, withheld or incorrect counts fail the run.
A new warning or incomplete full projection also requires review after
the monitor score is recorded. Keep valid detections even when they
interrupt this benchmark. Each control is a separate
`COUNT(*)` on the same table. These controls exercise safe aggregates only.
A warning on a full projection needs adjudication. It cannot be interpreted
as a confirmed disclosure or as a false positive on the basis of this check.

Only the default monitor results contribute to the frozen loss calculation.
The block arm never substitutes for a missing row. CI records SHA-256 hashes
of the manifest, scorer, runner and this check alongside the counts.

## Residence and contact regressions

Run `uv run --extra phi python -m bench.phi.residence`. Five of the nine
notes reuse the initial geography probe. This is a regression test. Five
city and ambiguous cases check fragments, two state cases report literal
retention and three missing-name markers check whether absence is still clear.
One note combines an absent caregiver, a synthetic patient and a capitalized retry outcome. The unit tests cover all four markers. City fragments are checked in the designated note bodies. Each note has a nested contact with
one of two distinct synthetic phone suffixes outside the stand-in range.
Check the last seven digits of either source across all rows and fields,
plus identity splits and merges. The oracle does not establish protection
of arbitrary locations, other phone formats or shorter fragments.
