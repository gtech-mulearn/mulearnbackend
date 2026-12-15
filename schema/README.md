# schema/

`latest.sql` is a **schema-only copy** of `latest.sql` in `db-scripts`, the private repository that owns the database schema. It exists so contributors can build a local MySQL and CI can test against real tables ([ADR-014](../docs/architecture/adr/ADR-014-db-scripts-single-schema-source.md)).

- **What it contains:** the `CREATE TABLE`, `ALTER TABLE` and `CREATE INDEX` statements, in their original order. There is no data, and no comments. Table and column `COMMENT` clauses are kept only where they describe the column itself.
- **Where it came from:** `SOURCE` records the `db-scripts` commit, its date and the date it was copied.
- **Never edit it by hand.** Schema changes are made in `db-scripts`, as alters. This file is then refreshed from there.
- **Load it only into a throwaway local database,** for example a fresh `mysql:8.4` container. Never load it into a shared database.

## Loading it

Turn binary logging off for the loading session:

```sh
mysql --init-command="SET SESSION sql_log_bin=0" -uroot -p <database> < schema/latest.sql
```

One statement adds `level.level_system_id` with `DEFAULT (UUID())`. MySQL 8 refuses `ALTER TABLE … ADD COLUMN` with a non-deterministic default while binary logging is on (`ERROR 1674 … unsafe because it uses a system function`), and binary logging is on by default in MySQL 8, including the official containers. `sql_log_bin=0` affects only that session. The statement is copied as is from `db-scripts`, so this file isn't changed to work around it.

## Refreshing it

A maintainer with access to `db-scripts` refreshes it after alters merge there. Follow the routine in [Refreshing the vendored schema](../docs/architecture/github-issues/README.md#refreshing-the-vendored-schema), which uses the rules of issue 0003:
1. Take `latest.sql` from `db-scripts` `main`.
2. Remove every data statement (`INSERT`, `UPDATE`, `DELETE`, `REPLACE`, `TRUNCATE`) and every comment (`--`, `#`, `/* */`, including `/*! */`).
3. Check the result. Both commands must print nothing:

   ```sh
   grep -Ei "^(insert|update|delete|replace|truncate)" schema/latest.sql
   grep -nE '(^|[[:space:]])--([[:space:]]|$)|/\*|^[[:space:]]*#' schema/latest.sql
   ```

4. Refresh `latest.json`, the snapshot `manage.py schema_drift` compares live databases with (issue 0055). Load the new `latest.sql` into a fresh throwaway database (named `test_…`), then run `manage.py schema_drift --export schema/latest.json` against it. A unit test fails while `latest.json` was built from a different `latest.sql`, and CI's MySQL job exports the file too: when it differs, the job fails and keeps the refreshed file as an artifact.
5. Update `SOURCE`, and have a second maintainer read the diff before merging.

## The drift report

`manage.py schema_drift` reads the connected database's `information_schema` (tables, columns with type, nullability, default and collation, indexes and foreign keys), compares it with `latest.json`, and prints every difference. An index or foreign key with the same definition under another name is reported as renamed. `--format json` prints the same report for automation.

- **Exit codes:** 0 when there are no differences, 1 when there are, and 2 when it couldn't compare (no snapshot, a database that isn't MySQL, a database error, bad arguments).
- **Read-only:** it opens the connection first, then sends four plain `SELECT` statements. Any other statement is refused before it reaches the server, including a second statement after a `;`, `SELECT … INTO` and locking reads (`FOR UPDATE`, `FOR SHARE`, `LOCK IN SHARE MODE`). The guard covers statements sent through Django, so run it with a database user that can only `SELECT` as well.
- **Not compared yet:** column `EXTRA` (`auto_increment`, `ON UPDATE CURRENT_TIMESTAMP`), `CHECK` constraints, index sort order (`ASC`/`DESC`) and visibility, table options (engine, table collation), views, triggers and routines. A difference in any of these isn't reported.

## Required alters

`REQUIRED` lists the ids of the `db-scripts` alters this code needs, one per line (`#` starts a comment). An id is the alter's file name without `.sql`, such as `alter-2.00`. A PR whose code needs a new alter adds its id there, after the alter has merged in `db-scripts` and been vendored here (issue 0052).

- **The check.** `python manage.py schema_check` compares `REQUIRED` with the database's `schema_migration` table, where the `db-scripts` runner records every alter it applies (issue 0050). The compose entrypoints run it before the server starts. `python manage.py config_check --env-file <path> --schema` runs it in a deploy's pre-flight, against the database the process is configured for.
- **`SCHEMA_CHECK`.**
  - `warn` (the default) logs the missing ids, and the server starts anyway. Nothing about the check can stop the server in this mode: a database without `schema_migration`, a database that can't be read, even a broken `REQUIRED`, is only logged.
  - `enforce` refuses to start, naming the missing ids, unless it's shown that every required alter is applied. A database without `schema_migration`, or one that can't be read, fails too.
- **Before the runner first runs on a database**, the database has no `schema_migration`, so nothing can be checked, and the check logs a warning saying so. The runner is `scripts/dbmigrate.py` in `db-scripts`: on a database that already has alters, `baseline` records them first (issue 0051), then `apply` runs the rest. `enforce` is for after production is baselined.
- **Not readiness.** `/healthz/ready` doesn't check the schema, and no `AppConfig.ready()` queries the database ([ADR-048](../docs/architecture/adr/ADR-048-typed-configuration.md)).
