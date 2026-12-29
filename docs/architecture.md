# Architecture

Lynchpin is organized around ownership and evidence quality rather than around
one database. Raw data remains with its capture system or export; each layer
adds a more queryable representation without erasing the layer below it.

## Layers

### 1. Owner-native inputs

Inputs include local application databases, append-only captures, provider
exports, repositories, and project-native ledgers. Their owners determine
write and retention policy:

- Sinnix owns host capture and service deployment.
- AI-session archives stay with Polylogue and are outside Lynchpin inputs.
- Git and GitHub own code/change records.
- Provider exports remain immutable source artifacts.

Lynchpin reads these inputs; ordinary analysis does not rewrite them.

### 2. Source APIs

`lynchpin.sources` converts owner-native records into typed Python values and
graduated APIs. A source module owns:

- discovery and availability checks;
- parsing and normalization local to that format;
- coverage bounds and source caveats;
- lazy iteration and safe caching;
- raw access when forensic detail is required;
- daily/session summaries when they can be derived without cross-source state.

Source modules do not become a second warehouse. Cross-source joins belong in
materialized products, the substrate, or analysis.

### 3. Canonical materialized products

Some formats require expensive discovery, deduplication, or normalization
before repeated analysis is practical. Materializers write these canonical,
rebuildable products under the configured derived root and record:

- input fingerprints;
- coverage and row counts;
- the producer and schema version;
- freshness and readiness;
- reasons a product cannot be rebuilt.

`python -m lynchpin.cli.materialize --all` plans the dependency-ordered work.
`--force` invalidates normal freshness decisions; `--strict` turns incomplete
readiness into a non-zero exit.

### 4. DuckDB substrate

The substrate is a coherent analytical snapshot over a selected time window.
Freshness validation resolves file identities and high-water timestamps from
the same captured inputs during an operation. After that snapshot closes,
validation compares against live inputs again.
Standalone product nodes retain that context through post-build verification.
A materialization run cuts its continuously written sources when it prepares,
before planning: the live ActivityWatch database through SQLite's online
backup, and the keylog and IRC day files as append-only prefixes with a fixed
roster. Planning, writers, verification and publication all read that cut, and
age contracts such as GitHub context's network TTL are judged at the cut time,
so writes after preparation belong to the next run instead of marking this
run's products stale before it can publish them.
Phone event reads freeze the day-file roster and verified append-only prefixes;
health coverage audits those captured inputs during promotion. Later arrivals
remain visible to the next operation.
Daily-signal materialization captures its selected inputs before parsing;
current-day keyboard inputs use an append-only prefix and closed files use
immutable copies. The output identifies the captured inputs even when live
producers advance during computation.
Reddit, Wykop and TheMotte account directories resolve to the named files
their daily readers consume. Optional files absent at capture are recorded
separately; their later appearance makes the product stale.

Substrate connections use a 4 GiB DuckDB memory budget, including serving
reads, candidate builds, recovery, and publication validation. DuckDB may
spill supported operations beside the database on the configured storage.
This budget leaves room for Python and other native allocations inside the
job cap; it does not bound Python collections. Budget failures remain explicit
and cannot publish an incomplete candidate.
Machine promotion stops on Python or DuckDB memory exhaustion, including
lake bootstrap and incremental reads. It records the stage failure rather
than attempting a larger full scan or treating the retained database as corrupt.

Promoters load canonical rows into typed tables for work, projects, personal
signals, machine state, GitHub/review context, claims, and graph products.

AgentCTL job observations are promoted into the work substrate through the native `agentctl job list --json --all` read route. They retain their source revision, route provenance, and lifecycle caveats while fields absent from that route remain unavailable. This does not make Lynchpin an AgentCTL client for execution: scheduling, cancellation, waiting, and supervision remain outside the source and substrate layers.

Every coherent build has a `refresh_id`. Readers select a materialized refresh
rather than joining arbitrary generations of tables. Substrate schema changes
may rebuild the database because source inputs and materialized products remain
the durable authorities. New databases omit the retired code snapshot tables.
Existing databases need no rebuild and retain any historical rows until a
full schema replacement.

The serving database also carries a `publication_id`, distinct from the logical
promotion `refresh_id`. Every candidate publication changes this ID even when
it updates a product inside the same promotion. The status manifest records the
ID, publication time, changed products, and a publication reason. Old
generations without this metadata have an unknown publication ID. An audited
index rebuild seeds from the newest publication and prefers serving on a
legacy timestamp tie.

Claim pages and claim detail share the highest-coverage materialized claims
refresh by default. A page returns both its `refresh_id` and serving
`publication_id`; pass the refresh ID with `next_offset` to keep later pages on
that logical generation. Detail responses include the same identities, including
when the pinned generation does not contain the requested claim. Explicit
refresh IDs are authoritative and never fall back to another generation.

The query surface supports stable readers, a structured JSON query DSL, and
SELECT-only SQL with bounded response pages. In the DSL, `limit` is the total
requested result scope and `max_rows` is the page size (at most 10,000 rows).
Continue with the returned `next_offset`, the same `order_by`, and the serving
`publication_id` as `expected_publication_id`; a changed publication is rejected.
SQL and DSL results include the selected serving refresh and, in
`freshness`, the recorded status, row count, window, and observation time of
the sources the query's tables map to, with per-status counts for every other
source; `detail: true` returns every source row. A table without a recorded
source mapping is listed as unmapped rather than attributed to a guessed
source. These rows describe the retained promotion. The separate freshness
status reports whether current inputs are known to differ; a recorded `ok`
source does not claim current acquisition coverage.

Raw tables keep every retained promotion, so a raw SQL result is history, not
one current snapshot, and `grain` says what each referenced table holds.
Lineage products (personal signals, activity content, title classifications,
and graph tables) store one partition per promotion: filtering `refresh_id`
returns only what that promotion replaced. Typed readers resolve a lineage
product at its newest eligible head, so a revised key reads its latest value
and a replaced or tombstoned key is absent, while the raw partitions keep each
earlier revision as evidence.

Explicit database paths are compared by resolved filesystem identity, so a
relative, `..`, or symlinked spelling of the serving database meets the same
write guard. A read-only fallback opens only the selected database's own
snapshot, and serving observations report the file DuckDB actually opened.
Unknown query fields and public action filters are rejected. Mutation is not
exposed through query tools.

Incremental promotion keeps its full window for complete snapshot families.
Activity-content and daily-signal partitions receive a separate replacement
tail because they inherit predecessor rows outside that range. A source error
rejects the candidate before expensive telemetry promotion; the serving
generation remains available.

### 5. Evidence graph

The graph represents facts and qualified relationships such as:

- project ↔ commit ↔ file/symbol;
- issue ↔ pull request ↔ commit closure;
- activity/focus/terminal evidence ↔ logical day;
- analysis claim ↔ supporting evidence;
- workload ↔ machine/service context.

Edges carry provenance and confidence. Weak keyword or temporal proximity
signals are optional and remain distinguishable from deterministic links.

The current `evidence_edge` table has a known integrity defect: 929,084 of
937,615 edges (99.09%) are orphaned because one or both endpoint nodes are
absent. Graph readers filter those rows out, so edge counts and traversals are
the resolving subset unless a response includes the `graph_integrity` caveat.
The defect is recorded on graph-serving responses and is not repaired in this
maintenance-only implementation.

The planned absorption drops this `evidence_edge` implementation rather than
migrating it. The replacement uses typed parent references with foreign-key
enforcement, which does not represent this defect class.

### 6. Products and interfaces

The graph, substrate readers, and analysis modules feed:

- current-state context packs and chronological timelines;
- project/code dashboards and maps;
- personal and machine analysis artifacts;
- readiness, coverage, and confidence reports;
- the eight-tool public MCP contract;
- explicit materialization and maintenance operations with receipts.

`lynchpin_status(view="materialization")` returns compact product status and
partition counts. Supply `source` to inspect one product and `detail=true` for
its paths and covered dates. Paired `start` and `end` dates report coverage of
that inclusive window without refreshing products. `tail_stale` distinguishes
new live input from historical repair requirements.

Materialization manifests retain the identity of each declared input file, including the SQLite WAL where applicable. A missing identity is unverified, and an input replacement invalidates the product even when the newest mtime and file count are unchanged. A materializer observes that identity before it reads, so a manifest never names a later input state than the one consumed; when a commit races the read, the manifest records `input_changed_during_read` and the product is not reused at that identity. A missing, locked, or unreadable owner database fails the acquisition and leaves the last published product in place; only a readable database with no rows is an observed-empty input. Date extrema describe observed event extent; only explicit covered dates or a source-specific verified index establish coverage between them. Raw capture directory mtimes do not supply event dates.

Generated artifacts live under the ignored local root or configured derived
root. Tracked documentation describes contracts, not generated personal
results.

`lynchpin_project` owns [campaign evidence and historical task products](reference/campaign-evidence.md). Its owner adapter acquires exact Beads revisions; callers do not construct task snapshots.

The `project_context` action returns independently covered task, graph evidence, retained runtime bindings, trajectory, and verification components. It reads one retained graph generation and reuses the graph context-pack projections without refreshing or reading raw sessions. Task and runtime revisions remain independent owner observations; they are never labeled as members of the graph generation. A missing graph or runtime owner leaves the other components available. The byte budget bounds the owner-selected `presentation`: task identities and native readiness, retained runtime bindings, salient evidence, recent trajectory and verification changes, with independent freshness and gaps. Each section reports observed and omitted row counts. Retained bindings do not establish that processes are live. Full-data JSON pointers resolve within the exact saved observation; replaying the owner request is not an exact runtime snapshot. Complete component data, owner references, source revisions, coverage, and payload digests survive even when that target is exceeded, so the gateway can retain the exact observation before budgeting its presentation. Exact graph/task replay selectors remain in `owner_ref`; runtime observations can change on replay. `lynchpin_catalog` publishes complete JSON input schemas for these project actions, generated from the same models that validate their public routes.

Schema setup applies metadata, migrations, tables, indexes and views in one owned DuckDB transaction. A setup or commit failure triggers rollback of that transaction. If the caller already owns a transaction, setup joins it and leaves commit or rollback to that caller. Failed rollback remains attached to the original error. This avoids partially installed schemas and a separate durable commit for every DDL statement.

## Freshness and convergence

CLI and library reads can rebuild bounded products inline. Personal MCP
queries read the retained products first. For stale, partial or missing inputs,
`meta.materialization_caveats` gives the reason, coverage and original build
or publication time when available. Missing products can still prevent an
answer. A `read` action never requests work.

A personal `converge` action requests one background job after the read if
incremental maintenance can help. The same AgentCTL `converge` operation
refreshes shared inputs and publishes the substrate for daily and media
queries. Live inputs can advance during a run. Automatic requests therefore
wait 24 hours after the latest publication or abandoned candidate, whichever
is newer. Every process reads the verified manifest's `publication_at` and
the newest candidate receipt's modification time. A missing or unreadable
publication time on an existing generation prevents an automatic request.
AgentCTL's `--if-idle` covers simultaneous requests. Explicit operations do
not use this delay.

`meta.convergence` identifies the job or explains why none was started.
`last_run` gives the time and outcome when known, including failed steps
when recorded. Those steps describe the shared job and may concern a
different input. During the waiting period `retry_after` gives the next
eligible time. A later query sees whatever has successfully published by then.

An unpinned substrate read compares the published
generation with current inputs for the requested window
(`substrate_read_freshness`): a full-scope graph build must cover the window,
and no input visible to it may have changed since publication. A stale window
that reaches into the trailing span incremental maintenance republishes, or
past the published end, starts `agentctl job start --if-idle lynchpin converge`.
The read is then answered from the published generation, reported as
`coverage_bound` with its refresh identity and publication time. Changed inputs
for older history are reported but do not start converge; they need an explicit
repair operation. Reads never build a generation in-process, and a short
freshness interval single-flights identical checks. Explicit refresh-pinned
reads remain immutable. Status surfaces report whether a result is ready,
degraded, missing, or stale and preserve the reason.
Browser, shell and IRC history and the daily signals list the days that hold
observations. When such a product is current and its last scan reached the
requested end, a missing day is a capture gap: promotion records the coverage
and leaves the day absent. For every other product a missing day may mean it
was never computed, and promotion refuses it. No product window extends past
the current logical day. Operator-day counters are stored as `0` when their
source was not observed; readers return null unless `sources_present` names it.
Raw SQL must apply that test itself. Generations published before 2026-12-28
did not record a quiet day of a complete log as observed, so there null can
also stand for a real zero.
Temporal signals keep a signal's earlier events in a replaced tail when its
source cannot be read, and list it under `unavailable_signals` in the manifest.
ActivityContent refuses to empty a retained day that no ActivityWatch index or
database spans.
Typed-table selection retains validated rows from degraded partitions while
preserving their source caveats. The newest status for a partition controls
eligibility: an error, unavailable, partial, or unknown status cannot reuse an
earlier ready observation. A degraded partition without rows is unavailable;
only an explicitly empty partition establishes a measured empty result.

`agentctl job start lynchpin materialize_plan` previews this bounded maintenance
selection, including check-only products. Its effective windows include graph
consumer preparation, resolved against one read-only selected serving generation.
It neither clones a candidate nor writes products. This is an observation, not a
reservation: execution rechecks the graph domain under its candidate. A missing
compatible baseline is an explicit preview failure.
An explicit all-products source plan is available through `python -m lynchpin.cli.materialize --all --plan-json`.
The live machine telemetry SQLite database serves machine reads and graph
promotion; incremental maintenance checks that source without rebuilding the large
NDJSON offline copy. `python -m lynchpin.ingest.machine_materialize` can refresh
that copy explicitly.
The on-demand `converge` operation uses the same candidate-based
incremental route as `promote_incremental`. It clones the previous serving
generation, refreshes selected source tails, and promotes the typed source facts
under the graph's refresh identity before atomic publication. A typed promotion
error rejects the candidate; unavailable sources remain explicitly degraded.
Products requiring an explicit
schema migration or lacking verified historical input identities remain
check-only, with their unavailable coverage recorded in the new generation.
Explicit plans read their selected upstream products during temporal and
ActivityContent computation, rather than starting recursive refreshes. Temporal
ActivityWatch freshness follows the selected derived partitions and graph
manifest; live database appends become relevant after graph publication. The
incremental source window ends at the current logical day boundary. ActivityContent
keeps title-use fact replacements in one SQLite transaction and can migrate a
damaged compatibility export from its retained facts.
Explicit recovery uses `repair_activitywatch_index` for the owner-database day
index and `recompute_activity_products` for dependent historical products.
`repair_git_facts -- --start <start> --end <end>` rebuilds the commit,
file-change and symbol-change artifacts from Git before their projection is
promoted. `migrate_google_takeout -- preview|apply` is the explicit Takeout
carrier rebuild: it stages the typed products and Gmail carrier, publishes
them only if every published Gmail message and each product's rows and date
coverage survive, and writes a receipt under the local repairs root. Recovery retains the previous
serving substrate and does not derive rich typed facts from graph nodes.
The explicit `repair_webhistory_base` operation calls the existing merge with
`--merge-only --output <candidate>`: it reads every retained canonical segment,
records their current identities, and skips raw browser extraction. Verify that
candidate before replacing a legacy merged carrier; its identities describe the
new base rather than an earlier run.
Unavailable owner readiness becomes missing dataset coverage with an unknown
count. Optional source errors remain visible and degrade the snapshot; required
source and graph errors still reject publication.
The incremental graph tail starts no later than the last compatible published
graph coverage end, even when source checkpoints advanced during a failed
publication. Its incremental window is capped at the current logical day boundary.
Each incremental candidate has a distinct graph refresh identity, including
repeated runs over the same date window, so its predecessor remains eligible.
A source success does not by itself establish a published graph generation.
Runtime and compact status report the recorded promotion time and freshness
alongside the refresh ID. Both use the same publication and candidate
receipts as automatic refresh requests. A failed, interrupted or cancelled
candidate after promotion appears in `last_run`. Serving freshness degrades
after 48 hours. The browser capture timer says nothing about publication.
For a dated source with a proven historical product more than 31 days behind,
each maintenance pass processes one bounded window. A manifest with an
unfinished window stays eligible on the next pass even if its input fingerprint
is current. Publication stops at the earliest scheduled source window end until
later passes catch up.
ActivityWatch derived reads resolve retained partitions under the configured
derived root after a root move. A failed window materialization is reported
to the reader rather than silently returning an older partition set.

After the materialization plan, promotion reads prepared canonical products
without starting another materializer inside its database connection. A stale
or unavailable requested window remains a failed read; proven closed history
can remain readable when only the open tail is stale. Operator daily fills check that
result before reading rows, so failed refreshes cannot appear as current data.
ActivityWatch derivation freezes the selected canonical index, its partitions, sleep and shell evidence, and the keyboard file roster after the upstream producer completes. Private operation-scoped copies remain selected through chunk construction and promotion; supporting filesystems clone extents without borrowing mutable source inodes. Manifests retain original source identities. Closed inputs must remain unchanged during capture. The currently open keyboard file uses a fixed byte prefix with bounded copying and byte-for-byte validation against the same source inode; later appends stay outside that prefix. Replacement, truncation or prefix changes refuse construction, as does a damaged private copy. Later producer changes become visible to the next operation, including new keyboard files; they cannot mix into the current generation. Other inputs retain their existing stability checks. Transparent refreshes extend a requested ActivityWatch window through the retained suffix affected by changed dated canonical partitions. The publication guard still rejects unproven reuse; undated carriers require an explicit full rebuild. Daily presence follows its caller’s prepared-read mode and reads the configured keyboard roster, so derivation cannot start another index writer. Receipts and incremental promotion use the actual completed rebuild window.

High-amplification canonical products use immutable logical partitions selected by an atomic manifest. ActivityWatch events and activity-content daily rows use logical days, keylog analysis uses logical days, and title metadata uses source months. A maintenance tail may replace only affected selections. Artifact bytes are content-addressed, so an unchanged partition keeps its path and inode on a warm rerun. Reuse and publication verify retained bytes against their full digest; a mismatch preserves the retained file and refuses publication. Ordinary paged reads do not rehash artifacts. GC planning excludes the selected partitions and caller-declared retained or in-flight generation roots, and introduces no deletion policy. The previous manifest remains the serving manifest until every new artifact has been staged, validated, and the replacement manifest has been fsynced.

Keylog analysis keeps separate checks for stable inputs and cache reuse. Closed capture files must remain unchanged through the scan. The reuse signature also observes the open capture file and requested window, so a later refresh sees appended events without repeatedly rejecting a scan while capture continues. Counters are kept per raw day file together with the byte offset already read and the modifier state at that offset, so a refresh reads only bytes appended since the previous one. A file that is replaced, shrinks, changes before its offset, or follows a file whose final modifier state changed is read again from its start. A final line without its newline is read once it is complete.

ActivityContent stages its daily rows, lifetime title totals, partition manifests and a native SQLite accumulator snapshot in a private generation. One atomic directory pointer selects the complete bundle after the accumulator closes and all files and directories are flushed. Readers resolve their selected path once before opening files. Failures before the selection change leave the previous complete bundle selected. After a selection, generations older than the one just replaced, interrupted candidates and adopted legacy files are removed; the product is regenerable from retained ActivityWatch inputs. A facts file alone does not prove bootstrap completion: its per-day totals must agree with the preserved daily history, allowing the export’s millisecond rounding. Unchanged unbounded requests reuse the selected bundle without creating another generation. A new generation clones the closed SQLite accumulator's extents instead of rewriting it; a legacy accumulator with a live WAL or journal is copied through the SQLite backup API. Declared input versions are recorded before acquisition and checked before selection, so a changed input cannot label old calculations as current.

ActivityContent records successful half-open computation windows separately
from dates having output rows. A computed empty day is known; a gap between
observed rows is not. Window receipts identify the acquired input revision and
retain predecessor coverage only when that exact revision is unchanged. Global
upstream replacements have no established date-local continuity guarantee:
historical rows remain retained but their earlier computation proof does not
automatically apply to the new input. Bounded promotion must recompute its
requested replacement window; legacy row bounds do not establish such proof.
Incremental promotion resolves its graph replacement domain before canonical
writes and prepares ActivityContent and personal daily signals for that same
domain. Native source tails retain their own scope. After a publication gap,
each incremental pass ends at most `CATCH_UP_MAX_DAYS` (31) days past the
published graph end and recomputes derived consumers across the backlog;
repeated `converge` passes reach the present. A replacement window that widens
after source preparation still requires an explicit bounded catch-up. A missing historical
title-usage accumulator cannot silently turn a bounded job into a full rebuild;
only explicit full or unbounded owner repair permits that bootstrap.

Personal substrate products (operator days, daily signals, activity-content days, buckets and title usage, title classifications) are promoted as refresh partitions over a predecessor chain in `substrate_product_lineage`. A partition's rows, tombstones and lineage row commit in one transaction, and its input is read completely before any write, so a failed read or write leaves the earlier partition and its metadata as they were; the promotion then records an `error` status and the candidate generation is rejected. An incremental partition replaces its predecessors' dated rows only inside the half-open range it read (`replacement_start`, `replacement_end`); rows outside that range stay visible, and every newer range in the chain hides ancestor rows, not only the nearest one. Traversal normalizes those half-open replacement ranges into a union, preserving gaps and legacy open ends while avoiding repeated exclusion predicates. Lifetime title totals compare the complete canonical keyed snapshot against their resolved predecessor, emitting changed keys and genuine tombstones without date clipping. This avoids losing surviving totals when corrected contributions change their first or last date. The comparison reads canonical aggregates, not raw capture history. Title-classification readiness reports the titles the refresh serves (`logical_row_count`), including titles inherited unchanged, rather than the rows that run wrote.

Operator-day promotion uses that same replacement tail instead of recomputing the global daily matrix. It requires a valid predecessor chain before acquiring the tail; a missing or broken chain reports a failed operator-day promotion and requires an explicit full bootstrap. Inherited rows retain their actual source presence and nullable signals, without claiming coverage for unknown earlier dates. Empty tails replace stale dates; readiness counts the resolved dates, including inherited rows, rather than only new writes. Older stored operator-day partitions without lineage remain readable as individual full partitions, but are not eligible as incremental predecessors. The existing `materialize-current-state --up-to current_state_operator_day` analysis route can explicitly bootstrap the selected date range. It acquires the same local sources as normal typed promotion, with external enrichment remaining opt-in, and publishes only the operator-day change through the existing candidate boundary. Canonical product reads cannot start nested writers; unavailable products remain unknown until their normal refresh. It does not advance the graph window or claim that other products were refreshed.

Default readers pass the requested date and project scope to generation selection. Personal lineage coverage includes successful predecessor windows, merging adjacent windows without bridging unscanned gaps. Coverage windows use exclusive ends even when a public date range includes its final day. A committed zero-row lineage partition remains eligible when it inherits or removes earlier rows; missing or cyclic ancestry is rejected. Unbounded claim browsing ranks complete logical graph heads by resolved claim coverage, preserving its coverage-first policy without selecting a superseded predecessor. Engineering throughput requires both commit and file-change readiness for its requested window. Workflow analysis reports unavailable materialization separately from a successfully scanned empty source.

The monolithic NDJSON and JSON carriers remain bounded migration adapters. They are retained until a full partition migration has passed row-count and coverage validation, all default readers have consumed the logical manifest for one release cycle, and the compatibility-read test has been retired. A future retirement change must remove the adapter and carrier together after those conditions are recorded in the release notes.

The normal lifecycle is:

1. Discover source readiness and coverage.
2. Plan missing or invalid materializations.
3. Build canonical products in dependency order.
4. Promote one coherent substrate snapshot.
5. Build graph and analysis products against that refresh.
6. Serve CLI/MCP queries with refresh and evidence metadata.

## Evidence levels

Lynchpin distinguishes:

- **fact** — directly parsed or deterministically computed from a named source;
- **association** — observational relationship with coverage and timeframe;
- **qualified inference** — rule/model output with explicit confidence;
- **causal claim** — supported by an experiment or design that justifies the
  causal language;
- **narrative** — bounded synthesis over the preceding evidence.

An upstream summary never becomes raw truth merely because it is convenient.
When evidence is incomplete, the product should say so rather than filling the
gap with a plausible story.

Canonical analyses use the configured subject analysis directory.
