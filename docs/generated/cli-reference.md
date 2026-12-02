# CLI Reference

Generated command reference for the current harness.

| Command | Purpose |
| --- | --- |
| `db-migrator doctor` | Check local runtime, required imports, writable output directories, and optional tools. |
| `db-migrator dry-run` | Generate DDL/risk reports without writing to target DB. |
| `db-migrator apply-ddl` | Execute target DDL after Safety Guard checks. |
| `db-migrator migrate-data` | Run v1.0 full DML batch migration. |
| `db-migrator apply-indexes` | Apply pending secondary indexes for the requested migration phase. |
| `db-migrator apply-foreign-keys` | Apply enabled foreign keys after data and their supporting indexes. |
| `db-migrator resume` | Resume from checkpoint state. |
| `db-migrator retry-failed` | Retry failed tables and tables with interrupted target commits. |
| `db-migrator validate` | Validate row counts, sampled checksums, and expected target structure. |
| `db-migrator migrate-incremental` | Run v1.1 watermark + upsert incremental migration. Pass `--repair-watermark-gaps` to apply detected NULL and earlier watermark differences. |
| `db-migrator self-test run` | Run Docker-based source seed, DDL, DML, and validation self-test. |
| `db-migrator package-check` | Check PyInstaller availability. |

Use `uv run db-migrator <command> --help` for exact options.
