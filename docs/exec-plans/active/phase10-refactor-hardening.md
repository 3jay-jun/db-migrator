# Phase 10: Refactor Hardening

## Scope

Phase 10 addresses post-v1 hardening items found during the refactoring audit. The first pass is intentionally narrow: fix runtime-risk issues before larger structural cleanup.

## SSOT Search

- Search command: `rg -n "incremental|commit_interval|_load_target_snapshot|target_schema_reader|parallel_table_count|target_lock|_writable_columns|resume_key_columns|_upsert_keys" src tests docs\exec-plans`
- Result: incremental commit accounting, target schema scan lifecycle, parallel DML locking, writable column selection, and key selection have existing implementations. Reuse or extract these instead of adding parallel rules.
- Search command: `rg -n "quote_mysql_identifier|quote_postgres_identifier|_quote_mysql_identifier|_quote_postgres_identifier|_mysql_quote|_postgres_quote|_qualified_table_name|qualified_table_name" src tests`
- Result: identifier quoting existed in adapters, core/manual_migration.py, core/foreign_keys.py, schema/column_plan.py, schema/object_checks.py, and GUI preview. Centralize implementation in schema/dialect.py while preserving adapter public imports.

## Checklist

- [x] Fix incremental migration commit interval accounting so commits are based on uncommitted rows.
- [x] Ensure target schema scan adapters are closed after metadata reads.
- [x] Add regression tests for incremental commit interval and target schema scan adapter cleanup.
- [x] Review parallel DML locking and document the next refactor boundary if it is not changed in this pass.
- [x] Add worker-specific target adapter factory for application-level parallel DML writes.
- [x] Extract writable column and key selection rules into schema table-selection SSOT.
- [x] Extract identifier quoting and qualified table naming into schema dialect SSOT.
- [x] Normalize MySQL/MariaDB `information_schema` result keys across server casing differences.
- [x] Default a blank MySQL/MariaDB source schema to its database name.
- [x] Map MariaDB/MySQL `BIT(1)` to boolean/`TINYINT(1)` and normalize byte values during MySQL writes.
- [x] Rebuild overwrite DDL from the source-mapped desired schema instead of stale target metadata.
- [x] Apply configured target types to CREATE/overwrite schemas as well as sync ALTER statements.
- [x] Publish live DDL and workflow phase events to the GUI log.
- [x] Reuse MySQL DDL connections within a command to avoid per-statement reconnect latency.
- [x] Render the primary migration button with an explicit gray disabled state while a run is active.
- [x] Normalize MariaDB `BIT(1)` byte values against MySQL boolean/tinyint values during validation.
- [x] Remove unused placeholder modules, legacy self-test samples, and unused pydantic-settings dependency.
- [x] Include GUI root PNG assets in package data.
- [x] Run focused tests.
- [x] Run full unit test suite.

## Validation Commands

```text
uv run pytest tests/unit/test_incremental.py tests/unit/test_application_service.py
uv run pytest
uv run pytest tests/unit/test_dialect.py tests/unit/test_mysql_ddl.py tests/unit/test_postgres_ddl.py tests/unit/test_foreign_keys.py tests/unit/test_indexes.py tests/unit/test_schema_pair_column_plan.py tests/unit/test_dry_run_report.py tests/unit/test_application_service.py tests/unit/test_gui_preview.py tests/unit/test_gui_table_grid.py
uv run pytest
uv lock
uv run pytest
uv run pytest tests/unit/test_mysql_source_adapter.py tests/unit/test_mysql_adapter_errors.py
```

## Side Effects

The intended code changes affect DB connection lifecycle and target commit timing. They should reduce leaked metadata scan connections and prevent excessive commits during incremental migration without changing batch read/write semantics.

## Data-loss review follow-up

- [x] Reuse the DDL safety decision for destructive sync DML, resume, and retry.
- [x] Rebuild the full source key set for each incomplete sync table before deleting missing target rows.
- [x] Block DDL before writes when an overwrite column plan is invalid or a full sync has target-only tables and an empty source scope.
- [x] Resolve omitted MySQL/MariaDB source schemas to the database name and show DDL preflight blockers in dry-run reports.
- [x] Verify in both directions with isolated PostgreSQL 17.12 and MariaDB 11.4.10.

The offscreen unit suite passed all 244 tests. The loopback CLI regression run passed 11 checks. Both database directions blocked protected sync DML with exit 2 and preserved target rows. Both recovery commands preserved source IDs 1–3 and deleted only target-only ID 9. Invalid overwrite types and nonexistent source schemas blocked every DROP. A MariaDB configuration with no source schema successfully resolved both source tables. Local run output is in `.tmp/p0-db/verification.log`.

Sync recovery streams each incomplete table again from its first row. This can increase source read and key tracking work during recovery.

## Incremental integrity and CLI outcomes

- [x] Restrict MySQL/MariaDB upsert updates to the selected key and surface secondary UNIQUE collisions as failures.
- [x] Roll back pending incremental writes on read, write, or commit failure and count only committed rows and batches in the report.
- [x] Return nonzero from CLI for failed incremental or checkpointed migration and for failed or mismatched validation.
- [x] Verify both directions with isolated PostgreSQL 17.12 and MariaDB 11.4.10.

All 252 unit tests passed. The 14 loopback checks covered insert and update UNIQUE collisions, rollback across batches and inside a failing batch, continuation with a separate table, successful reruns, validation exit statuses, and checkpointed migration and sync recovery. Confirmed collisions and failed validation returned exit 2 with reports available. Local logs are in `.tmp/p1-db/verification.log` and `.tmp/p1-db/verification-additional.log`.

MySQL/MariaDB upserts now perform a keyed locking read per row. The lock duration follows the existing commit interval.

## Full migration resume integrity

- [x] Roll back the pending full-migration transaction and save the last committed cursor after failure or cancellation.
- [x] Persist each target commit's batch checkpoints together and keep compatible legacy checkpoints readable.
- [x] Match full-migration keyset ordering to the complete resume key. Block legacy keyset checkpoints created under an incompatible order.
- [x] Inject write failures and verify resume and retry against isolated PostgreSQL 17.12 and MariaDB 11.4.10.

All 260 unit tests passed. Twelve bidirectional loopback scenarios covered failure before the first commit, failure after a committed prefix with a pending row, and composite UNIQUE keys with a conflicting physical column order. Both recovery commands produced exactly the source rows and a second recovery left them unchanged. Two additional loopback sync recovery checks passed. Local logs are in `.tmp/resume-db/verification.log` and `.tmp/resume-db/verification-sync.log`.

Parallel tables use independent target transactions. Callers sharing one target connection execute table transactions sequentially.

## Shared full and incremental mapping

- [x] Resolve per-table destination schemas and names through the shared schema pair plan.
- [x] Use the common column plan and mapped upsert keys for incremental writes.
- [x] Read metadata for mapped namespaces while limiting the extra namespace scope to explicitly mapped tables.
- [x] Verify full load followed by incremental INSERT/UPDATE in both directions with isolated PostgreSQL 17.12 and MariaDB 11.4.10.

All 262 unit tests passed. In each direction, the CLI loaded three tables, then applied three inserts and two updates to those same targets. Repeating the incremental window preserved the same row sets. Renamed composite keys, ignored columns, explicit defaults, destination-only values, the default namespace shadow table, and final checksums were verified. The self-test migration flow also passed in both directions against the isolated servers. Log files are `.tmp/mapping-db/verification.log` and `.tmp/mapping-db/verification-selftest.log`.

Metadata scans now include additional namespaces referenced by mapped tables. MariaDB requires mapped databases to exist before table DDL runs.

## Full migration indexes, foreign keys, and structure validation

- [x] Apply source-mapped secondary indexes and foreign keys after loading data, with supporting indexes applied before foreign keys.
- [x] Compare the expected mapped structure with the target catalog and return exit 2 for mismatches.
- [x] Verify both directions with isolated PostgreSQL 17.12 and MariaDB 11.4.10.

All 263 unit tests and 14 loopback checks passed. Both directions created three secondary indexes and one mapped composite foreign key. Validation rejected missing objects, a changed index definition, a changed foreign key action, and a changed column width. Reapplying matching objects issued no duplicate DDL. Logs are in `.tmp/structure-db/verification.log` and `.tmp/structure-db/verification-compatibility.log`.

## GUI dry-run approval scope

- [x] Require a successful GUI review for the current endpoints, selected tables, mappings, and policy before a destructive or production-target write.
- [x] Use the same loaded config and optional schema snapshot for confirmation and execution.
- [x] Reproduce cross-target approval reuse and verify the fix in both directions with PostgreSQL 17.12 and MariaDB 11.4.10.

The baseline GUI accepted A's review and deleted B's target-only row in both directions. The fixed GUI retained that row until B was reviewed, and a file change during confirmation left execution on B. Injected partial writes also confirmed that the GUI reports failure, stops later phases, and shows recovery. All 264 unit tests and six loopback checks passed. Logs are in `.tmp/gui-review-db/baseline.log` and `.tmp/gui-review-db/verification.log`.

## Incremental watermark reconciliation

- [x] Detect missing or changed rows under NULL and before the configured start watermark using mapped target keys and write columns.
- [x] Block the table's writes by default when gaps exist. Support explicit repair and report committed repairs separately.
- [x] Reproduce the omissions and verify detection, repair, and rerun in both directions with PostgreSQL 17.12 and MariaDB 11.4.10.

The baseline returned exit 0 in both directions with four omissions. Detection returned exit 2 and left the target table untouched. Repair applied four gaps plus the current-window row, preserving the exclusive end boundary. Reruns confirmed no remaining gaps or duplicate rows, including equivalent JSON from different drivers. All 267 unit tests and eight loopback checks passed. Logs are in `.tmp/watermark-db/baseline.log` and `.tmp/watermark-db/verification.log`.

## BIT values and explicit target type overrides

- [x] Bind MariaDB `BIT(1)` payloads as PostgreSQL boolean values, including keys used by incremental reconciliation.
- [x] Render and validate the configured native target type in overwrite CREATE statements.
- [x] Reproduce both failures and verify the fixes with isolated PostgreSQL 17.12 and MariaDB 11.4.10.

The baseline rejected `BIT(1)` payloads as `bytea` and recreated explicit `int unsigned` as signed `bigint`. The fixed full and incremental flows preserved `FALSE`, `TRUE`, and `NULL`. The overwrite flow preserved `int(10) unsigned` in the MariaDB catalog and loaded values through `4294967295`. Validation rejected signed `bigint` with identical values, and preflight protected existing rows from an unsupported override. All 273 unit tests and six loopback checks passed. Logs are in `.tmp/type-db/baseline.log` and `.tmp/type-db/verification.log`.

## GUI close, cancellation, and recovery

- [x] Keep the window open until the worker exits after either completion or cooperative cancellation.
- [x] Check cancellation at safe DDL and DML boundaries and expose resumable checkpoints when the application reopens.
- [x] Reproduce the shutdown failure and verify wait, cancel, and resume in both directions with PostgreSQL 17.12 and MariaDB 11.4.10.

Closing while the third write was pending reproduced Windows exit `0xC0000409` in both directions. Waiting closed normally after all commits. Cancelling closed normally after preserving IDs 1 and 2, rolling back ID 3, and recording a checkpoint for a selected table that had not started. Reopening and resuming copied the exact selected rows and left a third, unselected table untouched. All 275 unit tests and six loopback checks passed. Logs are in `.tmp/gui-close-db/baseline.log` and `.tmp/gui-close-db/verification.log`.

## GUI incremental execution

- [x] Synchronize the GUI switch and execution mode and route the primary button to the incremental service.
- [x] Load saved table mappings and watermark settings and confirm any unconfigured tables before writes.
- [x] Verify the real GUI button in both directions with isolated PostgreSQL 17.12 and MariaDB 11.4.10.

The baseline switch dispatched full migration and copied the end-boundary row in both directions. The fixed button applied a mapped update and insert within the half-open window, recognized a legacy qualified watermark, and preserved the unconfigured table. Cancelling the notice or selecting only unconfigured tables stopped before writes. All 277 unit tests and six loopback checks passed. Logs are in `.tmp/gui-incremental-db/baseline.log` and `.tmp/gui-incremental-db/verification.log`.

## Review audit and PK range checksum

- [x] Match all four P0 and twelve P1 entries in the original review to the fixes and verification records above.
- [x] Activate `verification.pk_range_checksum` with streamed PK ranges and lookups using the mapped target keys.
- [x] Verify middle-row corruption, matching data, and target-only rows in both directions with PostgreSQL 17.12 and MariaDB 11.4.10.

The baseline returned exit 0 after a value change at PK 6 while row counts and endpoint samples matched. The fixed option compared all four ranges and identified the mismatch in PKs 4–6 with exit 2. Identical data passed, and a target-only row returned exit 2 with ordinary row count validation disabled. Requests for tables without a primary key failed explicitly. All 279 unit tests and six loopback checks passed. Logs are in `.tmp/range-checksum-db/baseline.log` and `.tmp/range-checksum-db/verification.log`.

## Overwrite audit connection cleanup

- [x] Close the SQLite connection after each audit transaction completes.
- [x] Reproduce Windows file locking and verify persisted audit actions and immediate directory cleanup.

With cyclic garbage collection disabled, the baseline recorded the audit but failed to delete the temporary directory with `WinError 32`. The same test passed after the fix and confirmed the run completion and ordered `DROP`/`CREATE` records before deleting the directory. All 18 DDL execution tests passed. Logs are in `.tmp/overwrite-audit-lock/baseline.log` and `.tmp/overwrite-audit-lock/verification.log`.

## GUI bulk selection after search

- [x] Replace the selection with visible results when the operator clicks Select All.
- [x] Verify the GUI selection, review scope, and target reads with isolated PostgreSQL 17.12 and MariaDB 11.4.10.

The baseline selected and migrated three tables with one visible result. The fixed GUI reviewed and migrated only `sales_orders`. The hidden `audit_log` was absent from the target and the hidden `private_notes` retained its original row. All nine GUI table-grid tests passed. Logs are in `.tmp/gui-search-db/baseline.log` and `.tmp/gui-search-db/verification.log`.

## GUI target table status refresh

- [x] Reload target metadata after successful GUI writes and refresh the existing table rows in place.
- [x] Verify the status before and after a GUI migration to a mapped table in a separate MariaDB schema.

With isolated PostgreSQL 17.12 and MariaDB 11.4.10, both builds copied IDs 1 and 2. The baseline still showed `신규` after completion. The fixed GUI showed `기존` without a manual scan and preserved the search and selection. All 66 focused GUI and application service tests passed. Logs are in `.tmp/gui-status-db/baseline.log` and `.tmp/gui-status-db/verification.log`.

## Preserve reports across runs

- [x] Give each dry-run, incremental, and validation report a unique run directory under the configured output root.
- [x] Return the run path to both entry points and verify that later reports leave the original files and dry-run approval intact.

With test adapters and real files, the baseline incremental run overwrote the dry-run HTML. After the fix, two consecutive cycles preserved all six report sets byte for byte, kept the first dry-run approval valid, and still included execution artifacts from the output root in validation. All 282 unit tests passed. Logs are in `.tmp/report-preservation/baseline.log` and `.tmp/report-preservation/verification.log`.

## GUI dry-run cancellation

- [x] Pass the worker's cancellation token through dry-run and discard queued review results when cancellation was requested before GUI completion.
- [x] Click Cancel in the Qt GUI while a source catalog read is paused and verify the review gate after cancellation.

With Qt offscreen and a delayed test adapter, the baseline finished the review, opened its report, and passed the overwrite review gate. The fixed GUI logged cancellation, retained the previous report, and required a fresh review before overwrite. The regression test also rejected a queued success that already carried an approval. All 73 focused tests passed. Logs are in `.tmp/gui-review-cancel/baseline.log` and `.tmp/gui-review-cancel/verification.log`.

## GUI advanced settings and table preview

- [x] Save edited advanced options to the selected YAML and load that file's values when switching configurations.
- [x] Run table sample queries on the existing GUI worker and discard obsolete results when the destination changes or the dialog closes.

In the Qt GUI, the baseline showed 10,000 after saving 10,123 and processed zero timer events during a 751 ms test metadata lookup. The fixed GUI saved 10,123 in YAML and retained it after reopening the dialog and creating a fresh window. During the same delay it processed 23 timer events, accepted a text edit, and displayed the sample. It also applied the latest destination edit and closed the dialog safely during a lookup. All 80 focused tests passed. Logs are in `.tmp/gui-settings-preview/baseline.log` and `.tmp/gui-settings-preview/verification.log`.

## GUI controls and completion on short displays

- [x] Scroll the connection and table settings independently and keep migration controls, completion status, and the log in view.
- [x] Verify pointer clicks, completion, and target rows at screen heights of 768 px and 1040 px.

With Qt offscreen, Windows fonts, and separate source and target databases on isolated PostgreSQL 17.12, the baseline had a 1194 px minimum client height. At 768 px the primary button was outside the screen. At 1040 px the migration wrote three rows while the status was hidden and the log was clipped. The fixed GUI kept the button, `기본 이관 완료`, and latest validation log visible at both heights. Pointer clicks migrated and validated IDs 1, 2, and 3 at each height. All 14 focused tests passed. Logs and screenshots are in `.tmp/gui-compact-db/`.

## Cancel a dry-run while saving reports

- [x] Check cancellation between report writes and discard only the new run directory on cancellation, including late GUI results.
- [x] Reproduce and verify cancellation with real files, preserving a previously successful report.

In the Qt GUI with test adapters, clicking Cancel immediately after the JSON write left all three files in the baseline. The fix removed the cancelled run directory and preserved the prior HTML, JSON, and CSV byte for byte. No approval or automatic report opening occurred for the cancelled run, and overwrite required a fresh review. Regression tests covered cancellation after the final write and a late GUI success result. All 287 tests passed. Logs are in `.tmp/gui-review-save-cancel/baseline.log` and `.tmp/gui-review-save-cancel/verification.log`.

## Recover a target commit after process termination

- [x] Terminate the CLI after a real target commit and before saving the successful SQLite checkpoint in both database directions.
- [x] Keep a SQLite commit intent and commit the receipt with the target rows so both recovery commands can reconcile the outcome.
- [x] Verify primary-key and keyless tables, termination before commit, and interruption after the final sync delete.

On isolated PostgreSQL 17.12 and MariaDB 11.4.10, the baseline stopped with duplicate-key errors for primary-key tables, duplicated the committed prefix for keyless tables, and skipped interrupted tables on retry. After the fix all 12 loopback cases recovered the exact five source rows. Repeating each recovery preserved the rows. The target needs the receipt-table privileges described in [Checkpoint policy](../../../03-Preplan.md#12-checkpoint-정책). All 288 tests passed. Logs are in `.tmp/crash-resume-db/baseline.log` and `.tmp/crash-resume-db/verification.log`.

## Windows release executable verification

- [x] Build from a clean, isolated source snapshot through `scripts/build-gui.ps1` and verify the bundled application module origins.
- [x] Run the actual packaged executable on Windows and click the visible migration button in both database directions at both window heights.
- [x] Verify migrated values, incremental boundaries, completion labels, execution logs, and normal application exit.

The old executable exited without starting the GUI. Once the entry point was fixed, a rebuild also exposed a host ICU DLL conflict. The shared spec uses the GUI entry point and scans native dependencies through the Python and Windows system paths. The final isolated snapshot `1bbc867` matched 86 workspace build inputs and all 61 bundled application modules came from it. Using PostgreSQL 17.12 and MariaDB 11.4.10, the EXE passed the four native direction and window-size combinations. Each full migration copied two rows including Korean text and NULL, validated the mapped target, and recorded the target commit receipt. Incremental runs applied one update and one insert and excluded the end-boundary row. The 768 px and 1040 px windows both showed the execution button, completion status, and log. All 288 tests passed from the clean snapshot. Evidence is in `.tmp/exe-release-qa/`.
