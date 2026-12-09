# Phase 11: Migration recovery integrity

## Scope

Use the existing target commit receipt and SQLite intent to reconcile interrupted full migrations. Keep the existing sync recovery path, which rebuilds the full source key set before deleting rows. In incremental migrations, report an uncertain target commit separately and stop before processing the next table.

## Checklist

- [x] Keep target commit intent and atomic checkpoint publication for full migrations.
- [x] Roll back interrupted writes and verify that recovery resumes without replaying committed rows.
- [x] Report cancellation and uncertain commit outcomes through the application service.
- [x] Cover commit acknowledgement loss and cancellation in the existing recovery tests.

## Verification

- Focused migration, resume, incremental, and application tests: 104 passed.
- Local pytest suite: 290 passed. Live database integration was not run.
