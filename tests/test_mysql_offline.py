"""The MySQL-family profile rejects unsafe SQL before connecting."""

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta, timezone

import pytest

from migr8.adapters import create
from migr8.adapters.mysql import _check_bind_value
from migr8.config import Config, LockConfig, load
from migr8.errors import ConfigError, UsageError
from migr8.manifest import Mode
from migr8.sqltext import SqlSyntaxError

_BASE = Config(
    path=None,
    adapter="mysql",
    user="runner",
    dsn="127.0.0.1:13306",
    target_schema="my_database",
    lock=LockConfig("named", 0),
)


@pytest.mark.parametrize(
    "value",
    [
        datetime(2026, 12, 8, 9, tzinfo=UTC),
        datetime(2026, 12, 8, 9, tzinfo=timezone(timedelta(hours=2))),
        time(9, tzinfo=UTC),
        [(1, datetime(2026, 12, 8, 9, tzinfo=UTC))],
    ],
)
def test_aware_temporal_values_are_refused_including_nested_binds(value):
    with pytest.raises(UsageError, match="datetime and time values without tzinfo"):
        _check_bind_value(value)


def test_naive_temporal_values_are_supported():
    _check_bind_value(datetime(2026, 12, 8, 9))
    _check_bind_value(time(9))
    _check_bind_value([(datetime(2026, 12, 8, 9), time(9))])


@pytest.mark.parametrize("flavor", ["mysql", "mariadb"])
def test_config_defaults_to_a_namespace_named_lock(tmp_path, flavor):
    config = tmp_path / "migr8.toml"
    config.write_text(
        f'[database]\nadapter="{flavor}"\nuser="runner"\n'
        'dsn="[::1]:3306"\ntarget_schema="my_database"\n'
    )
    loaded = load(config)
    adapter = create(loaded)
    assert adapter.name == flavor
    assert adapter.normalized_namespace() == "my_database"
    assert loaded.lock == LockConfig("named", 0)
    assert len(adapter.lock_binding().removeprefix("named:")) == 64
    different_port = create(replace(loaded, dsn="127.0.0.1:3306"))
    assert adapter.lock_binding() == different_port.lock_binding()


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"dsn": "mysql://runner:password@localhost:3306/my_database"}, "host:port"),
        ({"dsn": "127.0.0.1:65536"}, "host:port"),
        ({"dsn": "[:::]:3306"}, "invalid IPv6"),
        ({"dsn": "db.example:3306"}, "tls_ca is required"),
        ({"target_schema": "MyDatabase"}, "lowercase ASCII"),
        ({"lock": LockConfig("file", 0)}, "provider"),
        ({"lock": LockConfig("named", 3601)}, "0..3600"),
        ({"options": {"mysql": {"autocommit": False}}}, "only supports tls_ca"),
    ],
)
def test_refuses_ambiguous_or_unsafe_configuration(changes, message):
    with pytest.raises(ConfigError, match=message):
        create(replace(_BASE, **changes))


def test_rejects_an_invalid_tls_ca_bundle(tmp_path, monkeypatch):
    ca = tmp_path / "invalid.pem"
    ca.write_text("invalid certificate")
    monkeypatch.setenv("MIGR8_PASSWORD", "test-only")
    adapter = create(replace(_BASE, options={"mysql": {"tls_ca": str(ca)}}))
    with pytest.raises(ConfigError, match="cannot load the mysql TLS CA bundle"):
        adapter.connect()


@pytest.mark.parametrize(
    "text",
    [
        "/*! COMMIT */ SELECT 1",
        "SELECT 1 /*M! + 2 */",
        "SELECT /*+ SET_VAR(foreign_key_checks=OFF) */ 1",
        "SELECT 1; SELECT 2",
        "SELECT 'unterminated",
        "SELECT * FROM `unterminated",
    ],
)
def test_lexer_refuses_executable_comments_hints_and_ambiguous_text(text):
    with pytest.raises(SqlSyntaxError):
        create(_BASE).normalize_sql(text)


@pytest.mark.parametrize("text", [r"SELECT 'a\nb'", r'SELECT "a\nb"', r"SELECT 'a\'b'"])
def test_source_literal_backslashes_are_refused_before_submission(text):
    with pytest.raises(SqlSyntaxError, match="use binds"):
        create(_BASE).normalize_sql(text)


@pytest.mark.parametrize(
    "text",
    [
        "SELECT 1--2",
        "SELECT 1 # COMMIT;\n",
        "SELECT '/*! prose */; `m8_history`'",
        'SELECT "double ""quoted"" string with ;"',
        "SELECT value FROM `back``tick`",
        "WITH c AS (SELECT 4 AS value) SELECT value FROM c;",
        "SELECT 1.2",
        "SELECT .5, 1., .5e+0, 1.e0",
    ],
)
def test_reads_have_consistent_quoting_and_comments(text):
    adapter = create(_BASE)
    statement = adapter.normalize_sql(text)
    adapter.admit_statement(statement, mode=Mode.RESTARTABLE, in_batch=False)


@pytest.mark.parametrize(
    "text",
    [
        "SELECT GET_LOCK('x', 0)",
        "SELECT RELEASE_ALL_LOCKS()",
        "SELECT LOAD_FILE('ignored')",
        "SELECT 1 INTO OUTFILE 'ignored'",
        "SELECT @x := 1",
        "SELECT 1 FROM other_db.t",
        "SELECT 1 FROM other_db.9table",
        "SELECT 1 FROM other_db.9",
        "SELECT 1 FROM `other_db`.9table",
        "SELECT a.id FROM t AS a",
        "SELECT * FROM `m8_history`",
        "SAVEPOINT new",
        "SET foreign_key_checks=0",
        "START TRANSACTION",
        "CALL proc()",
        "LOAD DATA LOCAL INFILE 'ignored' INTO TABLE t",
        "INSERT DELAYED INTO t VALUES (1)",
    ],
)
def test_side_effecting_or_unsupported_sql_is_refused(text):
    adapter = create(_BASE)
    with pytest.raises(UsageError):
        adapter.admit_statement(adapter.normalize_sql(text), mode=Mode.ATOMIC, in_batch=False)


@pytest.mark.parametrize(
    "text",
    [
        "CREATE TABLE t (id INT) ENGINE=MyISAM",
        "CREATE TABLE t AS SELECT 1",
        "CREATE TEMPORARY TABLE t (id INT)",
        "CREATE TABLE t LIKE other",
        "CREATE VIEW v AS SELECT 1",
        "ALTER TABLE t ENGINE=MyISAM",
        "ALTER TABLE t ADD COLUMN c INT, ENGINE=MEMORY",
        "DROP TABLE t, second",
        "TRUNCATE TABLE t",
    ],
)
def test_ddl_allow_list_refuses_out_of_profile_objects(text):
    adapter = create(_BASE)
    with pytest.raises(UsageError):
        adapter.admit_ddl(adapter.normalize_sql(text))
