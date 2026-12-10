# migr8

[![Tests](https://github.com/mrbald/migr8/actions/workflows/ci.yml/badge.svg)](https://github.com/mrbald/migr8/actions/workflows/ci.yml)
[![Python 3.12 through 3.15](https://img.shields.io/badge/Python-3.12%E2%80%933.15-blue)](https://github.com/mrbald/migr8/blob/main/pyproject.toml)
[![PyPI](https://img.shields.io/pypi/v/migr8)](https://pypi.org/project/migr8/)
[![License](https://img.shields.io/badge/license-AGPL--3.0%20%7C%20commercial-blue)](https://github.com/mrbald/migr8/blob/main/LICENSING.md)

migr8 is a database migration tool written in Python. I liked how Flyway let me put migrations in order, run them, and see what the database had applied. I wanted that workflow in Python, with plain SQL for a schema change and a Python function when a backfill needs a loop. [Flyway](https://github.com/flyway/flyway)

One TOML manifest lists migrations in execution order. Three commands apply them (`migrate`), verify their recorded fingerprints (`validate`), and show what remains (`status`). The database keeps the history. The SQLite version needs only the Python standard library.

## Try it with SQLite

Use Python 3.12–3.15 on macOS or Linux. This example runs straight from a checkout and creates a local database under `examples/sqlite/build/`.

```sh
git clone https://github.com/mrbald/migr8.git
cd migr8/examples/sqlite
../../migr8 migrate
../../migr8 validate
../../migr8 migrate
```

The first run creates an orders table, inserts 2,500 rows and backfills their region in batches of 500. The last command prints `no pending migrations`. Open the [manifest](https://github.com/mrbald/migr8/blob/main/examples/sqlite/manifest.toml) and the [Python backfill](https://github.com/mrbald/migr8/blob/main/examples/sqlite/migrations/003-backfill-region/migration.py) to see what ran.

## Supported databases

Install from the repository root in a virtual environment. MySQL and MariaDB support starts with migr8 0.3.0.

| Database | Install from checkout | Schema changes |
|---|---|---|
| SQLite on a local POSIX filesystem | `python -m pip install .` | Supported DDL can be atomic. |
| PostgreSQL | `python -m pip install '.[postgres]'` | Supported DDL can be atomic. Concurrent indexes use restartable mode. |
| Oracle | `python -m pip install '.[oracle]'` | DDL uses restartable mode. |
| MySQL 8.4, InnoDB | `python -m pip install '.[mysql]'` | Supported table and index DDL uses restartable mode. |
| MariaDB 11.8, InnoDB | `python -m pip install '.[mariadb]'` | The same DDL profile, tested on MariaDB. |

The current release is 0.4.0; install a server profile from your package index with, for example, `python -m pip install 'migr8[mysql]>=0.4.0'`. The MySQL and MariaDB adapters each require a dedicated database on one writer. Their example includes separate configurations and one shared manifest. [MySQL and MariaDB example](https://github.com/mrbald/migr8/tree/main/examples/mysql) · [Configuration and SQL limits](https://github.com/mrbald/migr8/blob/main/docs/MANUAL.md#mysql-and-mariadb) · [Tested versions](https://github.com/mrbald/migr8/blob/main/docs/ACCEPTANCE.md)

## Run a single file

The 0.4.0 release build also produces `migr8-0.4.0.pyz`. With a manifest and configuration in the current directory, use the archive directly.

```sh
python3 /path/to/migr8-0.4.0.pyz validate --offline
```

SQLite works with the standard library. For a server database, install its `runtime-<extra>.txt` closure in a virtual environment and run the same file with that environment’s Python. The GitHub release includes checksums for its artifacts. [Releases](https://github.com/mrbald/migr8/releases) · [Release process](https://github.com/mrbald/migr8/blob/main/docs/RELEASING.md)

## When a migration stops

An **atomic** migration commits its work and its success record together. A **restartable** Python migration can commit batches. Write the data change and its checkpoint inside the same `with ctx.transaction()` block. On a retry, migr8 re-enters the function and the function reads its saved checkpoint.

If a server disconnects during a commit, migr8 exits with code 4. Rerunning `migr8 migrate` reacquires the namespace lock and reads durable history before deciding what remains. A changed successful migration fails validation. An amended active migration requires `migr8 migrate --recover ID`. [Recovery guide](https://github.com/mrbald/migr8/blob/main/docs/MANUAL.md#recovery) · [Exit codes](https://github.com/mrbald/migr8/blob/main/docs/SPEC.md#113-exit-codes)

## Using migr8

- Check a manifest before deployment with `migr8 validate --offline`. Use `--json` for machine-readable output. [User manual](https://github.com/mrbald/migr8/blob/main/docs/MANUAL.md)
- Run a migration job in a container or configure Oracle wallets, TNS aliases and proxy authentication. [Container job](https://github.com/mrbald/migr8/tree/main/deploy/container-job) · [Oracle connections](https://github.com/mrbald/migr8/blob/main/docs/ORACLE-CONNECTIONS.md)
- Inspect transaction guarantees and the live test evidence. [Specification](https://github.com/mrbald/migr8/blob/main/docs/SPEC.md) · [Architecture](https://github.com/mrbald/migr8/blob/main/docs/ARCHITECTURE.md) · [Acceptance report](https://github.com/mrbald/migr8/blob/main/docs/ACCEPTANCE.md)
- Work on the project or build release artifacts. [Contributor checks](https://github.com/mrbald/migr8/blob/main/AGENTS.md) · [Test databases](https://github.com/mrbald/migr8/blob/main/testenv/README.md) · [Release process](https://github.com/mrbald/migr8/blob/main/docs/RELEASING.md)

migr8 is available under AGPL-3.0-only or a separate commercial license. [License](https://github.com/mrbald/migr8/blob/main/LICENSE) · [Commercial terms](https://github.com/mrbald/migr8/blob/main/COMMERCIAL.md)
