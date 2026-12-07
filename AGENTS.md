# Working on migr8

The [implementer](.claude/agents/implementer.md) explores, plans, implements and tests. A fresh [reviewer](.claude/agents/reviewer.md) gets the request, complete diff and check results. Fix findings and recheck. The owner accepts the result.

Lead with behavior or action. Preserve transaction hazards, exit codes and recovery steps. Date and scope measurements.

## Checks before a change is done

```sh
uv sync --locked --all-extras
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy
.venv/bin/coverage run -m pytest -m 'not oracle and not postgres and not mysql and not mariadb'
.venv/bin/coverage report
testenv/dbctl.sh test
testenv/test_mysql_tls.sh
```

Start the [disposable databases](testenv/README.md) for the live gate. Report unrun checks as **NOT RUN**. `uv run --locked ty check` is advisory.
