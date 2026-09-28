# Phase 11: Migration recovery integrity

## Scope and SSOT search
`rg -n 'rollback|checkpoint_failed_after_commit|commit_interval|build_resume_plan|success=True' src tests`
identified existing DML, incremental, checkpoint and application result paths. Extend these paths; keep full and incremental migration separate.

## Checklist
- [ ] Block partial sync resume and ambiguous transaction recovery.
- [ ] Roll back uncommitted work and resume from the last committed cursor.
- [ ] Persist commit intent before target commit; atomically publish batch checkpoints.
- [ ] Report table failure/cancellation accurately through the application service.
- [ ] Add fault-injection regression tests and run focused/full suites.
- [ ] Update architecture/recovery documentation.

## Verification
`uv run pytest tests/unit/test_dml_migration.py tests/unit/test_resume_retry.py tests/unit/test_incremental.py tests/unit/test_application_service.py tests/unit/test_recovery_integrity.py`
`uv run pytest`
Live DB integration requires external database services; Docker availability will be recorded.
