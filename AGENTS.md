# Lynchpin Agent Contract

> Repository instructions for Lynchpin. Keep this document flat, current, and
> focused on editing rules; architecture and source catalogues belong in `docs/`.

## Mission

Lynchpin is a local-first evidence and analysis platform. It reads heterogeneous
captures, exports, repositories, and project-native ledgers through typed source
adapters; builds reproducible materialized products and a coherent DuckDB read
model; and exposes evidence graphs, analyses, context packs, CLI commands, and
MCP tools.

Raw inputs remain owned by their capture system or provider export. The
repository contains reusable code, schemas, contracts, and neutral fixtures—not
the operator's datasets or generated personal results.

## Working Stance

- Preserve evidence semantics. Missing coverage is not zero activity, an
  association is not causation, and a generated narrative is not a source.
- Prefer one canonical route. Remove superseded adapters, aliases, plans, and
  parallel representations when their replacement is established.
- Read related source, promoter, substrate, graph, MCP, and test paths before
  changing a cross-layer contract.
- Run focused production-route tests for the changed contract. When a workflow
  requires AgentCTL verification, use the operation mapped by the current
  `.agentctl/project.toml` descriptor.
- Commit and push verified work directly to `master` unless the operator or an
  active workflow says to hold.
- New batch admission is closed. Use native changes and declared operations;
  historical batch records remain readable.

## Tasks

Durable project work lives in Beads (`bd`, see the global `beads` skill). Create
a linked Beads item for discovered work that will outlive the current
change. `issues.jsonl` is a reviewed public technical record; interaction logs
and local database state are not publication surfaces.

## Public Repository Boundary

Treat every tracked file, commit message, branch, tag, Beads issue, CI log, and
GitHub discussion as public.

- Generic adapters, schemas, analyses, and neutral synthetic fixtures belong in
  Git. Secrets, private datasets, captures, exports, transcripts, narratives,
  identity profiles, and unrelated personal information do not.
- Operator-specific identities, vocabularies, classifications, life events, and
  filesystem roots come from external configuration.
- `.agent/`, root `.claude/`, `.lynchpin/`, and Beads data
  (`.beads/issues.jsonl`, `.beads/interactions.jsonl`) are local-only.
- Before committing, review the complete staged diff as public content. A path
  or regex check cannot decide whether arbitrary prose or fixture data is safe.
- If there is any doubt whether material belongs in the public repository,
  confirm with the operator before committing it.
- Publish only `master`. Never push `--mirror`, `--all`, or `--tags`; review any
  proposed additional ref independently.
- If private material enters history, stop publication and rewrite the allowed
  branch. A later deletion does not remove the historical blob or message.

## Architecture

```text
owner-native inputs
        │
        ▼
lynchpin/sources/       typed, lazy, coverage-aware adapters
        │
        ▼
lynchpin/ingest/        explicit canonical-product materializers
        │
        ▼
lynchpin/substrate/     coherent DuckDB refreshes and stable readers
        │
        ├──────────────► lynchpin/graph/      evidence and context packs
        └──────────────► lynchpin/analysis/   deterministic analyses
                                      │
                                      ▼
                           CLI and eight-tool MCP contract
```

Key ownership boundaries:

- `core/` owns configuration, provenance, coverage, serialization, date/time
  primitives, and shared analytical types.
- `sources/` owns source-local discovery, parsing, normalization, and caveats.
- `ingest/` owns explicit imports and rebuildable canonical products.
- `substrate/` owns the derived DuckDB schema, promotion, refresh coherence,
  snapshots, views, and readers.
- `graph/` owns cross-source relations, readiness, timelines, movement, and
  context packs.
- `analysis/` owns deterministic project, personal, machine, and ecosystem
  products.
- `mcp/` owns the consolidated public tool registry and internal action routes.
- AI-session ingestion and interpretation belong to Polylogue. Lynchpin reads
  its other owner-native sources independently.

## Data and Analysis Invariants

1. Source modules are read APIs. Ordinary analysis does not mutate owner-native
   inputs.
2. DuckDB is a rebuildable read model, never a replacement for raw evidence.
3. A coherent query uses one `refresh_id`; do not mix generations silently.
4. Export-bounded coverage and continuous-capture gaps are different states.
5. Use `core.primitives.logical_date` for logical-day bucketing instead of raw
   `datetime.date()` calls.
6. Cross-source joins belong downstream of source-local normalization.
7. Canonical claims identify artifact/refresh, timeframe, denominator, method,
   and degraded or missing coverage.
8. MCP personal queries serve retained products and label stale or partial
   results with their original time. Only `converge` queries may request a
   background refresh. Check the latest publication and failed candidate
   receipt first, even after a restart. Wait at least 24 hours after either
   outcome. A `read` action never requests work. CLI and library reads can
   refresh inline. No query mutates owner-native inputs or serves stale results
   as current. Explicit maintenance remains auditable and dry-run by default.
9. Use typed boundary errors where callers need to distinguish unavailable
   sources, schema mismatch, coverage failure, and materialization failure.
10. LLM synthesis may explain measured products; it may not redefine them.

## Development Workflow

The supported environment is Nix-first:

```bash
direnv allow
# or
nix develop
```

Use ordinary commands for short foreground work:

```bash
pytest -q                         # default non-live test suite
just lint                        # Ruff
just typecheck                   # strict maintained mypy slice
just check                       # lint + typecheck + tests
python -m lynchpin.mcp --self-check
python -m lynchpin.cli.materialize --help
python -m lynchpin.cli.current_state --start YYYY-MM-DD --end YYYY-MM-DD
```

Do not invoke tests through `.venv/bin/python`; use the devshell environment.
Live/private integrations remain explicitly marked and are excluded from the
default suite. Heavy or scheduled work uses the declared AgentCTL operations:

```bash
agentctl job start lynchpin check
agentctl job start lynchpin materialize_plan
agentctl job start lynchpin promote_incremental
agentctl job start lynchpin converge
```

The `check` operation runs lint, maintained type checks, and the default tests. `materialize_plan`
previews the typed catalog; `promote_incremental` refreshes stale source tails
and promotes the affected window; and `converge` runs the complete maintenance
sequence and is the routine way to advance the published substrate. `backfill`
rebuilds and publishes the whole history; it takes hours and is needed only for
evidence older than the published graph.
Read the descriptor for required operation arguments and current mappings.

When changing a contract:

- source change → check its typed models, coverage/readiness, materializer, and
  source tests;
- substrate change → check schema version, promoter, reader/view, snapshot
  coherence, MCP route, and migration/rebuild behavior;
- graph/analysis change → check provenance, weak-evidence behavior, refresh
  selection, and generated-artifact location;
- MCP change → update the internal action implementation, public registry
  metadata, contract tests, and the eight-tool self-check together.

Generated products belong under the configured derived root or ignored
`.lynchpin/` state. Do not commit generated personal analyses, local caches,
substrate databases, operation receipts, or scratch packets.

## Documentation

| Topic | Canonical document |
| --- | --- |
| External overview and quick start | `README.md` |
| Layer boundaries and lifecycle | `docs/architecture.md` |
| Source roles and families | `docs/reference/data-sources.md` |
| Machine/performance evidence | `docs/reference/observability-model.md` |
| Polylogue ownership boundary | `docs/lynchpin-polylogue-boundary.md` |
| Canonical analysis rules | `lynchpin/analysis/METHODOLOGY.md` |

Update the owning document when a contract changes. Do not add tracked planning
documents, generated reports, migration diaries, or duplicate API catalogues.
