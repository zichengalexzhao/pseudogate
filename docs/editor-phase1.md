# PostgreSQL Phase 1 editor contract

This fixture-backed contract describes the PostgreSQL Phase 1 profile. The existing
`pseudogate.editor` API stays at version 1, with its four MCP methods and unchanged replies. `pseudogate.editor_person` and `studio-v1` flow, resolver,
local page and SVG exports are separate contracts. PostgreSQL is the only engine in this
profile. There is no raw PostgreSQL person reader: both person and agent previews use
protected reads. The MCP server does not depend on Studio or this profile.

## Identity and compatibility

The [canonical artifact](../tests/fixtures/editor-phase1-postgres.json) contains a JSON
Schema (draft 2020-12) with a complete replay under `examples`. Its identity is
`editor-postgres-phase1`, profile version `1`, over editor API version `1`. Its schema
models trusted host-visible results; the replay envelope is not an MCP message or a
proposed set of new MCP tools.

Pin SHA-256 of the exact UTF-8 file bytes, including the final LF; do not hash parsed JSON
or normalize it first. The [separate provenance manifest example](../tests/fixtures/editor-phase1-wheel.example.json)
records that one digest and deliberately has no wheel or qualification. A qualified
manifest replaces `status` with `qualified` and records `wheel` (`distribution`,
`version`, `filename`, `source_commit`, `sha256`, `requires_python` and `extras`),
`dependencies` (`filename`, `sha256`) and `qualification` (`python_version`, `platform`
and the executed clean-install check's immutable evidence reference). `extras` includes
`postgres`.

`dependencies` points to the exact hashed requirements export kept beside the wheel.
Use the existing clean-wheel qualification route's locked export, with the Phase 1
PostgreSQL extra: `uv export --locked --no-dev --no-emit-project --extra postgres` in
the qualified source checkout. Keep markers and hashes. The trusted installer checks
both file digests before installing, uses hashes for the dependency installation, and
installs the independently verified wheel without resolving dependencies again. Before
import, the host checks the isolated environment's installed distribution names and
versions against that platform and Python version's requirements from the pinned export.
Missing or different packages fail closed. A version listing alone does not verify
package bytes; that is the job of the pinned clean installation.
The package owner records these facts from an actual qualified build, not from a name,
source checkout or fixture.

Verify the trusted manifest, fixture and artifact pins, runtime and dependency range
before importing the installed interface. Once loaded, require the specified profile and
version, editor API version, engine and all fixture `required_capabilities` before
opening, cleaning or sending a request. Capability names are a set; ignore unknown
advertised names, never use them as permission. A fixture pass does not satisfy any
runtime requirement. Fail closed on mismatch, unqualified wheel or missing support;
never fall back to the legacy wire or a direct database route. An incompatible field,
operation or interpretation needs a new profile version (and a new editor API version
if it breaks that API), not an edit to the v1 contract or its pins.

| Artifact or proof level | Standalone MCP | Editor or Studio acceptance |
| --- | --- | --- |
| Published PyPI `0.4.0` | Clean synthetic stdio check served four tools and denied a write. | Lacks both editor modules; incompatible. |
| Earlier Gateway source with editor API v1 | Existing MCP contract; no Studio dependency. | Legacy tools and person API only. The historical Studio wire replay is not installed-package proof. |
| PostgreSQL Phase 1 schema and replay | No MCP change. | Defines the additive interface; not a running implementation or a wheel. |
| Gateway source with the trusted PostgreSQL profile | No MCP change. | Exposes the profile capabilities and runtime envelopes. Source alone does not qualify an installed wheel. |
| `studio-v1` flow/page artifact | Not part of MCP. | Separate compatibility and package qualification; it cannot satisfy the editor profile. |
| Qualified installed candidate | Must verify standalone clean install and external MCP independently. | Requires exact build pins, supported profile and both-repository integration proof. Not yet verified for this profile. |
| Released compatible pair | Recheck the actual released package in a clean install. | Repeat the installed Studio journey on the released artifact. Clean desktop, live provider and independent user proof remain separate. |

## Trusted PostgreSQL session

The installed `pseudogate.editor` module exposes `PHASE1_PROFILE`, `PHASE1_PROFILE_VERSION`,
`PHASE1_ENGINE` and `PHASE1_CAPABILITIES` separately from `API_VERSION` and the legacy
`CAPABILITIES`. `open_phase1` checks the requested profile, versions, engine and capability
set before resolving the source. Require all six capabilities in the pinned fixture for
Phase 1. Neither these Python constants alone nor a fixture replay qualifies a package.

A trusted Studio host may set `postgres_agent_role` in its owner-controlled Gateway
configuration to use an existing login with a restricted effective role. Keep this
selection out of tool arguments. A role admission failure at open maps to
`protection_unavailable`. Never retry with the role removed. The host should show
the configured role separately from the login. A dedicated reader login provides
stronger isolation. See the [Postgres connection guide](../README.md#postgres).

Pass `open_phase1` the owner-approved Gateway configuration and the required effective
`ProtectionState`, using the `protection` shape below. The session checks the state for
an exact match; it does not rewrite settings or lower a floor. The runtime supports
explicit `detect: names` or `detect: off`, regular or strict mode, and the effective
cleaner the Gateway can start. It will not admit value-scan configurations that can serve
name-only decisions after an unavailable sample, PHI, `public` exemptions or the legacy
SQL-retaining audit log. It does not disable an owner's audit to open a session. A trusted
caller can pass a separate local `receipt_log` path to `open_phase1` for JSON Lines persistence.
Use one writer process per regular receipt file. Gateway sessions in that process may share
it; other processes must not append to it. No file is written by default. When configured,
Gateway writes each safe activity record before releasing
its event. A receipt or write failure withholds the result. Explicit close releases the file. To
investigate a connection or configuration problem, run the existing `pseudogate check`
in the operator's terminal; its detailed diagnostics do not go in the shared event.

Pass a fresh opaque action ID to open, catalog, query or close; catalog and reads can include
an opaque turn ID. `session.opened` and explicit `session.close` return lifecycle events.
Exiting the context also drains resources, without creating an action event. `session.schema`
returns a `catalog` event with vetted tables and visible columns, not descriptions or samples.
`session.run_query` and `session.describe_table` return `protected_read` events. Pass the
catalog's `{"schema": "…", "table": "…"}` object to `describe_table` for an exact protected
sample. It accepts an exact bare name or display label only if that string matches one table.
Sample replies include cleaned table notes when text cleaning is enabled.
The `reply` holds the checked result; the receipt is separate. `Phase1Failure.event` has a
fixed code and next step, plus a receipt only when it can be safely built and, if configured,
written. Do not use legacy error text as a fallback. A lost PostgreSQL connection revokes the handle, including its cached
catalog; the old handle does not reconnect. Close and explicitly reopen to recheck protection
and create a fresh session. Close and reopen before changing the trusted connection or policy.

For reads, the subset distinguishes PostgreSQL's own statement timeout from a server-confirmed
user-requested cancellation when PostgreSQL supplies the recognized diagnostic. SQLSTATE
`57014` by itself does not qualify. Unrecognized diagnostics, including localized variants,
get no cancellation claim. This interface does not initiate cancellation from the editor.
Closing waits for an admitted operation and drains the Gateway; it is not an interrupt.

## Fields and owners

The trusted binding negotiates first, then opens an owner-configured PostgreSQL source.
Open supplies an opaque Studio action ID and the owner-approved Gateway configuration
through trusted local inputs, not through the provider or this replay envelope. Only a
live trusted Gateway handle permits catalog discovery, protected bounded reads and close.
Catalog takes an action and an optional turn; the host may select a vetted table
from the returned catalog. A protected read takes the action, optional turn and one
PostgreSQL `SELECT`. Close takes the session and action but no provider turn. The caller
never assigns a query ID. These are operation inputs, not new MCP arguments or a second
configuration format.

| Fields | Owner and meaning |
| --- | --- |
| Profile, engine, API version, capabilities | Gateway reports what it actually supports. Studio checks all required fields before using a source. |
| `source`, `protection`, `session_opened`, `session_closed` | Studio supplies only owner-approved connection and policy inputs to the trusted Gateway. Gateway reports that the PostgreSQL source is configured and protection is effective, never connection material or credentials. |
| `protection.mode`, `detection`, `text_cleaning`, `token_scope`, `owner_exemptions` | Gateway reports effective behavior, not requested settings. Studio supplies the owner floor and must not lower it. If Studio cannot verify a required protection or exemption, do not proceed. |
| `catalog.tables`, columns, types and protection | Gateway emits only policy-visible, vetted metadata. `as_configured` means not transformed by this Gateway policy, not a finding that a column contains nothing personal. |
| `protected_read.reply` | Gateway enforces a bounded read-only `SELECT` and returns only checked reply text. The trusted Studio host determines what explicitly authorized context reaches the provider. No partial reply when protection or output checks fail. |
| `failed.failure` and `failed.operation` | Gateway reports a stable `code` and fixed `next_step`; a pre-import negotiation failure can also be made locally by Studio. No driver exception, SQL, secret, database address or caller-supplied message travels in these fields. |
| `link.session_id`, `link.query_id` | Gateway assigns a fresh session ID per successful open. It assigns a fresh query ID for each admitted protected-read attempt before policy validation, including pre-execution refusal. No query ID for catalog, open, close or a request that never enters the session. |
| `link.turn_id`, `link.action_id` | Studio allocates fresh opaque IDs in trusted code. A turn may have several actions; each dispatch or retry is a new action. Null turn means no provider turn. Do not copy provider IDs, connection labels or tokens into these fields. |
| `receipt` | Gateway owns this row-free record. It is attached to the exact event link, not joined by time. Studio owns its detached inspector projection and may not backfill it from human rows or model reasoning. |

Within a session, every catalog table, accessed table, column, exemption and applied
protection uses the same PostgreSQL identity: separate `schema` and `table` strings,
and a separate `column` string when needed. Values are exact vetted catalog identifiers,
not SQL spelling or an address. Preserve dots, quotes and case as data, comparing each
component without splitting, folding or joining on dots. Use Gateway's own quoting when
building SQL, and do not expose an identifier that fails vetting.

`detection` describes column detection; `text_cleaning` reports the effective detector
and its scope separately. `off` has scope `none`. With a detector, `marked_columns`
means only columns marked for cleaning. `all_returned_text` means every returned text
cell, as with effective `clean_free_text: true`. Neither covers provider prompts or
promises to find every value. Check the detector and scope against the owner floor;
marked-column cleaning does not satisfy a requirement for all returned text. PHI mode
has a session token key; it cannot report `configured_key`.

`session_id` is null if no session was opened. When a stale request is refused, keep the
original ID only if it can be matched to its original trusted action, never a new
session. The fixture uses an ID prefix and 32 lowercase hexadecimal digits. Generate
fresh random ID values in the trusted processes; IDs are not bearer capabilities.
Check all applicable IDs against the recorded dispatch,
with exact equality and correct source scope. Inconsistent, duplicate, missing or late
links do not attach to another action. Mark the evidence incomplete instead of inferring
it. An unavailable source, unsupported write, invalid SQL, unknown table or unavailable
protection has a distinct recovery code. A timeout does not prove cancellation;
`cancelled` requires confirmed cancellation. Explicitly retry with a new action, never
automatically after a refusal. Restore protection rather than bypassing it.

## Safe SQL, receipts and retention

Raw requested SQL travels only from the trusted host to Gateway for that live attempt.
It is not durable history, audit content, a diagnostic or default provider context.
`requested_sql` and `executed_sql` in receipts are separately derived, non-executable
structural displays, never execution inputs. Do not copy comments, literals (including
numbers and tokens), bind values, hash/pad material or unvetted identifiers. Do not treat
normalization, SQL parsing or ordinary pattern cleaning as sufficient to authorize a
display. The runtime builds a `SQL shape:` display from fixed SQL structural tokens and
placeholders. Neither identifiers nor literal text ever come from that token stream. Exact
vetted catalog names are carried separately. When no safe display can be built, especially
for unparsed or refused input, mark it `withheld`; never fall back to raw SQL. A safe receipt is not approval to attach
SQL to a provider request.

A `metadata` receipt distinguishes catalog reads from query execution. It does not claim
the database performed no metadata I/O. Catalog receipts have no query ID or SQL
display. A `query` receipt belongs to an admitted session and query ID. A `failed` event
that never reached admission has no query ID or receipt. `failed.receipt: null` means
there is no safe receipt available; it does not assert that nothing ran. For a
pre-execution refusal, executed SQL is not applicable. A `read_only` failure happened
before execution, so any receipt must be `refused`. For a late protection failure,
withhold the reply even if a query ran. Without a delivered protected reply, row count
and truncation are not applicable. An `ok` receipt cannot belong to a failed event.
`cancelled` is reserved for a confirmed cancellation, not a timeout.

Each measurement has either `state: available` and a typed `value`, or
`state: unavailable` and a `reason`: `not_applicable` for no such measurement,
`not_reported` for unobserved or unknown, `withheld` for unsafe to disclose, and
`unsupported` when the backend cannot supply it. Zero, `false`, and an observed empty
list are not missing data. Accessed tables and columns are vetted references for
observed accesses, not inferred from SQL that did not run. Record applied protections,
not requested ones. The runtime reports known references for direct reads and simple
two-table inner or left joins with qualified inputs and an explicit ON condition.
An unambiguous output alias may sort a grouped result. Scopes where the
executed rewrite does not establish catalog access stay `not_reported`. `row_count` counts
rows delivered in a protected reply, `truncated` describes that reply and `elapsed_ms` is
elapsed milliseconds for the Gateway operation.
`executed_sql` may describe multiple executed statements, in execution order, only if
all can be safely shown. Bytes and cost are available only when measured or reported;
no estimation from time or rows. Cost uses a decimal string and currency. The replay's
receipt values illustrate the contract; they are not measurements from a live run.

The Phase 1 JSON Lines log retains the exact activity link, row-free receipt and fixed
failure code where applicable. It never serializes the legacy audit entry or the protected
reply. It does not backfill reads from a failed dispatch or incomplete search metadata.
The standalone legacy audit option is unchanged and may retain raw SQL. Studio may retain the vetted
receipt and a separate, explicitly allowed snapshot of what the provider actually
received, under its local retention policy. Neither may retain raw replies, raw SQL,
unvetted context, human rows, credentials, keys or model reasoning in logs. Keep
configuration and authorized display state out of agent tools, persisted transcripts
and ordinary logs. A checked protected reply still depends on the configured policy;
the contract does not guarantee that detectors find every sensitive value.

Close revokes the host's dispatch authority immediately. The Gateway close result means
owned work has drained and resources are closed. Retire pending actions, drop late
replies, release live data and revoke session-bound context when a session closes or the
source, key or policy changes. Reconnect uses a new ID and freshly verified protection;
do not reuse old permissions or automatically attach previous tokens or context. Token
continuity is scoped to the same compatible protection and token key, or to the same
session when the effective mode uses a session key. Close does not delete prior approved
local history or recall what a provider already received; retention and deletion are
separate from revocation.

## Replaying the two fixtures

- [Gateway editor-v1](../tests/fixtures/editor-v1.json) remains unchanged and belongs to
  the existing editor and MCP tests. The [historical Studio replay export](../tests/fixtures/editor-v1-studio.json)
  keeps the original bytes, including its historical provenance fields, so Studio's
  existing digest guard still works. The gateway and person payloads are identical.
  Neither v1 file establishes wheel provenance for this profile.
- From the Gateway checkout, run `uv run python scripts/replay_editor_phase1.py
  tests/fixtures/editor-phase1-postgres.json tests/fixtures/editor-phase1-wheel.example.json
  NEW_EXPORT`. It checks the exact pin, validates the embedded schema, exports the replay
  and imports the result again. Use `--check` with an independently produced export.
  The verifier rejects duplicate keys and action/query IDs, unknown sessions, reuse of a
  turn across sessions, and activity admitted after close. These checks validate a
  transcript, not a live host's original dispatch authority.
- Preserve nulls, booleans, arrays, values and types in that round trip. Keep the new
  profile out of the v1 replay and reject changed bytes or substituted flow/page
  artifacts. Test legacy replay with the recorded demo `shop.sql` bytes. Git checks the
  pinned fixture and shop paths out with LF regardless of platform defaults.
- These fixtures use made-up data. Run the configured-source, error and audit journeys
  against real installed runtime implementations once those parts are available.
