
### Frozen operational coverage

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
