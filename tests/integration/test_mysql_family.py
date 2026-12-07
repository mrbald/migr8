"""Run the bounded InnoDB profile and its failure boundaries on both servers."""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from textwrap import dedent, indent

import mysql_support
import pymysql
import pytest
import support
from proxy import DirectionalProxy

from migr8.adapters import create
from migr8.adapters.base import Boundary
from migr8.config import load
from migr8.errors import Exit
from migr8.manifest import Language
from migr8.testing import hooks

_CREATE = """
    CREATE TABLE IF NOT EXISTS migr8_probe (
        id INT PRIMARY KEY,
        value INT NOT NULL
    ) ENGINE=InnoDB
"""


@pytest.fixture(
    params=[
        pytest.param("mysql", marks=pytest.mark.mysql),
        pytest.param("mariadb", marks=pytest.mark.mariadb),
    ]
)
def rig(request, tmp_path, monkeypatch):
    engine = request.param
    with mysql_support.connect(engine) as observer:
        mysql_support.clear(observer)
        config = mysql_support.configuration(tmp_path, engine)
        monkeypatch.setenv("MIGR8_PASSWORD", mysql_support.test_password(engine))
        try:
            yield engine, config, observer
        finally:
            mysql_support.clear(observer)


def _entry(root, mid, mode, text, *, language="sql"):
    file = "up.sql" if language == "sql" else "migration.py"
    support.unit(root, mid, {file: text})
    return {"id": mid, "path": mid, "mode": mode, "language": language, "entry": file}


def _snapshot(observer):
    return mysql_support.query(observer, "SELECT id, value FROM migr8_probe ORDER BY id")


def _tables(observer):
    return {row[0] for row in mysql_support.query(observer, "SHOW TABLES")}


def _migrate(config, manifest, **kwargs):
    return support.migrate_report(config, manifest, **kwargs)


def test_apply_validate_status_and_resume_checkpoints(rig, tmp_path):
    _, config, observer = rig
    batch = """
        def migrate(ctx):
            if ctx.progress.get("first") is None:
                with ctx.transaction():
                    ctx.execute("UPDATE migr8_probe SET value = %s WHERE id = 1", (20,))
                    for key in ("first", "A", "a", "a "):
                        ctx.progress.set(key, "1")
                    ctx.progress.set("x" * 128, "🌱" * 1000)
                    ctx.progress.set("first", "2")
                raise RuntimeError("after first batch")

            assert ctx.progress.get("first") == "2"
            assert ctx.progress.get("a ") == "1"
            assert ctx.progress.get("x" * 128) == "🌱" * 1000
            with ctx.transaction():
                ctx.executemany(
                    "INSERT INTO migr8_probe (id, value) VALUES (%s, %s)", [(2, 40), (3, 60)]
                )
                ctx.progress.set("second", "1")
    """
    manifest = support.manifest(
        tmp_path,
        [
            _entry(tmp_path, "create-probe", "restartable", _CREATE),
            _entry(tmp_path, "seed-probe", "atomic", "INSERT INTO migr8_probe VALUES (1, 10)"),
            _entry(tmp_path, "batch-probe", "restartable", batch, language="python"),
        ],
    )
    for command in ("status", "validate"):
        report = support.report_for(command, config, manifest)
        assert report.exit_code == Exit.NOT_INITIALIZED
        assert not _tables(observer)

    stopped = _migrate(config, manifest)
    assert stopped.exit_code == Exit.MIGRATION_FAILED, stopped
    assert _snapshot(observer) == ((1, 20),)
    assert mysql_support.query(
        observer, "SELECT prog_key, prog_value FROM m8_progress ORDER BY prog_key LIMIT 4"
    ) == ((b"A", "1"), (b"a", "1"), (b"a ", "1"), (b"first", "2"))

    result = _migrate(config, manifest)
    assert result.exit_code == Exit.OK, result
    assert result.executed == ["batch-probe"]
    assert _snapshot(observer) == ((1, 20), (2, 40), (3, 60))
    assert mysql_support.query(observer, "SELECT * FROM m8_progress") == ()
    assert mysql_support.query(
        observer, "SELECT attempt FROM m8_history WHERE migration_id = 'batch-probe'"
    ) == ((2,),)
    assert support.report_for("validate", config, manifest).exit_code == Exit.OK
    result = _migrate(config, manifest)
    assert result.exit_code == Exit.OK and result.executed == []


def test_metadata_definition_damage_and_unique_active_are_detected(rig, tmp_path):
    _, config, observer = rig
    manifest = support.manifest(
        tmp_path, [_entry(tmp_path, "create-probe", "restartable", _CREATE)]
    )
    result = _migrate(config, manifest)
    assert result.exit_code == Exit.OK, result

    adapter = create(load(config))
    adapter.connect()
    try:
        adapter.acquire_lock()
        adapter.insert_active_row(
            seq=2, migration_id="a", fingerprint="f", language=Language.PYTHON
        )
        with pytest.raises(pymysql.IntegrityError):
            adapter.insert_active_row(
                seq=3, migration_id="b", fingerprint="f", language=Language.PYTHON
            )
        adapter.rollback()
    finally:
        adapter.close()

    mysql_support.query(observer, "DROP INDEX m8_history_one_active ON m8_history")
    mysql_support.query(observer, "CREATE INDEX m8_history_one_active ON m8_history (active_slot)")
    assert support.report_for("status", config, manifest).exit_code == Exit.METADATA_DAMAGED
    result = _migrate(config, manifest)
    assert result.exit_code == Exit.METADATA_DAMAGED
    assert "physical definition" in result.message


def test_wrong_lock_binding_is_refused_even_when_lock_is_free(rig, tmp_path):
    _, config, observer = rig
    manifest = support.manifest(
        tmp_path, [_entry(tmp_path, "create-probe", "restartable", _CREATE)]
    )
    first = _migrate(config, manifest)
    assert first.exit_code == Exit.OK, first
    mysql_support.query(observer, "UPDATE m8_meta SET lock_binding = 'wrong'")
    second = _migrate(config, manifest)
    assert second.exit_code != Exit.OK
    assert "lock binding" in second.message
    assert mysql_support.query(observer, "SELECT lock_binding FROM m8_meta") == (("wrong",),)


def test_lock_holder_survives_commit_and_status_takes_no_lock(rig, tmp_path):
    _, config, observer = rig
    manifest = support.manifest(
        tmp_path, [_entry(tmp_path, "create-probe", "restartable", _CREATE)]
    )
    adapter = create(load(config))
    adapter.connect()
    try:
        adapter.acquire_lock()
        adapter.begin()
        adapter.commit()
        binding = adapter.lock_binding().removeprefix("named:")
        assert mysql_support.query(observer, "SELECT IS_USED_LOCK(%s)", (binding,)) != ((None,),)
        assert _migrate(config, manifest).exit_code == Exit.LOCK_NOT_ACQUIRED
        assert support.report_for("status", config, manifest).exit_code == Exit.NOT_INITIALIZED
        assert not _tables(observer)
    finally:
        adapter.close()
    result = _migrate(config, manifest)
    assert result.exit_code == Exit.OK, result


def test_refuses_existing_nontransactional_storage_before_creating_metadata(rig, tmp_path):
    _, config, observer = rig
    mysql_support.query(observer, "CREATE TABLE migr8_other (id INT) ENGINE=MyISAM")
    manifest = support.manifest(
        tmp_path, [_entry(tmp_path, "create-probe", "restartable", _CREATE)]
    )
    result = _migrate(config, manifest)
    assert result.exit_code == Exit.USAGE and "non-InnoDB" in result.message
    assert _tables(observer) == {"migr8_other"}


def _migration_scope(mode: str, source: str) -> str:
    body = dedent(source).strip()
    if mode == "restartable":
        body = "with ctx.transaction():\n" + indent(body, "    ")
    return "def migrate(ctx):\n" + indent(body, "    ") + "\n"


@pytest.mark.parametrize("mode", ["atomic", "restartable"])
def test_caught_actual_deadlock_does_not_allow_a_following_write(rig, tmp_path, mode):
    flavor, config, observer = rig
    mysql_support.query(observer, _CREATE)
    with observer.cursor() as cursor:
        cursor.executemany("INSERT INTO migr8_probe VALUES (%s, 0)", [(i,) for i in range(1, 101)])
    manifest = support.manifest(
        tmp_path,
        [
            _entry(
                tmp_path,
                "deadlock",
                mode,
                _migration_scope(
                    mode,
                    """
                ctx.execute("UPDATE migr8_probe SET value=1 WHERE id=1")
                try:
                    ctx.execute("UPDATE migr8_probe SET value=2 WHERE id=2")
                except Exception as exc:
                    if not exc.args or exc.args[0] != 1213:
                        raise
                try:
                    ctx.execute("UPDATE migr8_probe SET value=99 WHERE id=1")
                except Exception:
                    pass
                """,
                ),
                language="python",
            )
        ],
    )

    statement_calls = []
    deadlock_received = []
    with mysql_support.connect(flavor) as blocker, ThreadPoolExecutor(max_workers=1) as pool:
        mysql_support.query(blocker, "SET SESSION innodb_lock_wait_timeout=5")
        mysql_support.query(blocker, "START TRANSACTION")
        mysql_support.query(blocker, "UPDATE migr8_probe SET value=3 WHERE id BETWEEN 2 AND 100")
        waiter_started = threading.Event()
        waiting = []

        def wait_on_row_one():
            waiter_started.set()
            mysql_support.query(blocker, "UPDATE migr8_probe SET value=4 WHERE id=1")

        def install(adapter):
            execute = adapter.execute

            def race(statement, params):
                statement_calls.append(statement.text)
                if "value=2" not in statement.text:
                    return execute(statement, params)
                waiting.append(pool.submit(wait_on_row_one))
                assert waiter_started.wait(2)
                try:
                    return execute(statement, params)
                except pymysql.Error as exc:
                    deadlock_received.append(exc.args[0])
                    raise

            adapter.execute = race

        result = _migrate(config, manifest, adapter_hook=install)
        assert waiting, result
        waiting[0].result(timeout=7)
        mysql_support.query(blocker, "ROLLBACK")

    assert deadlock_received == [1213]
    assert all("value=99" not in call for call in statement_calls)
    assert result.exit_code == Exit.MIGRATION_FAILED, result
    assert mysql_support.query(observer, "SELECT SUM(value) FROM migr8_probe") == ((0,),)
    history = mysql_support.query(observer, "SELECT status FROM m8_history")
    assert history == (((b"ACTIVE",),) if mode == "restartable" else ())


@pytest.mark.parametrize("mode", ["atomic", "restartable"])
def test_hidden_commit_plus_author_error_is_reported_as_contract_violation(rig, tmp_path, mode):
    _, config, observer = rig
    mysql_support.query(observer, _CREATE)
    manifest = support.manifest(
        tmp_path,
        [
            _entry(
                tmp_path,
                "hidden-end",
                mode,
                _migration_scope(
                    mode,
                    """
                ctx.execute("INSERT INTO migr8_probe VALUES (1, 10)")
                raise RuntimeError("author error after the hidden commit")
                """,
                ),
                language="python",
            )
        ],
    )

    def install(adapter):
        execute = adapter.execute

        def hidden_commit(statement, params):
            result = execute(statement, params)
            adapter._query("COMMIT AND CHAIN")
            return result

        adapter.execute = hidden_commit

    result = _migrate(config, manifest, adapter_hook=install)
    assert result.exit_code == Exit.CONTRACT_VIOLATION, result
    assert _snapshot(observer) == ((1, 10),)
    assert not mysql_support.query(observer, "SELECT 1 FROM m8_history WHERE status='SUCCESS'")


@pytest.mark.parametrize("boundary", ["atomic", "batch", "ddl"])
@pytest.mark.parametrize("delivered", [False, True], ids=["request-dropped", "reply-dropped"])
def test_lost_ack_stops_and_next_run_reconciles_the_observed_branch(
    rig, tmp_path, boundary, delivered
):
    flavor, config, observer = rig
    port = int(os.environ[f"MIGR8_{flavor.upper()}_PORT"])
    if boundary == "ddl":
        entry = _entry(tmp_path, "work", "restartable", _CREATE)
    elif boundary == "atomic":
        mysql_support.query(observer, _CREATE)
        entry = _entry(tmp_path, "work", "atomic", "INSERT INTO migr8_probe VALUES (1, 10)")
    else:
        mysql_support.query(observer, _CREATE)
        entry = _entry(
            tmp_path,
            "work",
            "restartable",
            """
            def migrate(ctx):
                if ctx.progress.get("done") is None:
                    with ctx.transaction():
                        ctx.execute("INSERT INTO migr8_probe VALUES (1, 10)")
                        ctx.progress.set("done", "yes")
            """,
            language="python",
        )
    manifest = support.manifest(tmp_path, [entry])

    def completed_boundary():
        if boundary == "ddl":
            return "migr8_probe" in _tables(observer)
        if _snapshot(observer) != ((1, 10),):
            return False
        if boundary == "atomic":
            return mysql_support.query(observer, "SELECT status FROM m8_history") == (
                (b"SUCCESS",),
            )
        return mysql_support.query(observer, "SELECT prog_value FROM m8_progress") == (("yes",),)

    with DirectionalProxy("127.0.0.1", port) as proxy:
        interrupted_config = mysql_support.configuration(tmp_path, flavor, proxy_port=proxy.port)
        armed = []
        observed = []
        false_cleanup = []

        def cut_when_evidenced():
            deadline = time.monotonic() + 6
            try:
                while time.monotonic() < deadline:
                    if delivered and proxy.held_bytes["to_client"] and completed_boundary():
                        observed.append(True)
                        return
                    if not delivered and proxy.held_bytes["to_server"]:
                        observed.append(False)
                        return
                    time.sleep(0.02)
            finally:
                proxy.reset_clients()

        def arm():
            assert not armed
            if delivered:
                proxy.hold_responses()
                proxy.discard_held = True
            else:
                proxy.drop_requests()
            worker = threading.Thread(target=cut_when_evidenced)
            armed.append(worker)
            worker.start()

        def install(adapter):
            def instrument(name):
                original = getattr(adapter, name)

                def check():
                    if adapter.latch.unknown:
                        false_cleanup.append(name)
                    return original()

                setattr(adapter, name, check)

            for name in ("close", "release_lock", "rollback"):
                instrument(name)
            if boundary == "ddl":
                operation = adapter.execute_ddl

                def dropped(statement):
                    arm()
                    operation(statement)

                adapter.execute_ddl = dropped
            else:
                target = (
                    Boundary.ATOMIC_COMPLETION
                    if boundary == "atomic"
                    else Boundary.RESTARTABLE_BATCH
                )

                def before_commit(current, phase):
                    if current == target and phase == hooks.BEFORE_COMMIT:
                        arm()

                hooks.register(before_commit)

        failed = _migrate(interrupted_config, manifest, adapter_hook=install)
        assert len(armed) == 1, failed
        armed[0].join(7)
        assert not armed[0].is_alive()
        assert observed == [delivered]
        assert failed.exit_code == Exit.UNKNOWN_OUTCOME and failed.connection_discarded, failed
        assert not false_cleanup
        hooks.clear()

    config = mysql_support.configuration(tmp_path, flavor)
    binding = create(load(config)).lock_binding().removeprefix("named:")
    assert mysql_support.query(observer, "SELECT GET_LOCK(%s, 2)", (binding,)) == ((1,),)
    assert completed_boundary() == delivered
    assert mysql_support.query(observer, "SELECT RELEASE_LOCK(%s)", (binding,)) == ((1,),)

    resumed = _migrate(config, manifest)
    assert resumed.exit_code == Exit.OK, resumed
    if boundary != "ddl":
        assert _snapshot(observer) == ((1, 10),)
    assert mysql_support.query(observer, "SELECT status FROM m8_history") == ((b"SUCCESS",),)
    assert mysql_support.query(observer, "SELECT 1 FROM m8_progress") == ()


def test_initialization_can_complete_a_recognizable_metadata_prefix(rig, tmp_path):
    _, config, observer = rig
    adapter = create(load(config))
    adapter.connect()
    try:
        adapter.acquire_lock()
        adapter._create_metadata_object("m8_history")
    finally:
        adapter.close()
    manifest = support.manifest(
        tmp_path, [_entry(tmp_path, "create-probe", "restartable", _CREATE)]
    )
    read = support.report_for("status", config, manifest)
    assert read.exit_code == Exit.NOT_INITIALIZED
    assert _tables(observer) == {"m8_history"}
    result = _migrate(config, manifest)
    assert result.exit_code == Exit.OK, result
    assert {"m8_meta", "m8_history", "m8_progress", "migr8_probe"} == _tables(observer)


_STRICT_SERVER_MODES = {
    "STRICT_TRANS_TABLES",
    "NO_ENGINE_SUBSTITUTION",
    "NO_ZERO_DATE",
    "NO_ZERO_IN_DATE",
    "ERROR_FOR_DIVISION_BY_ZERO",
    "ONLY_FULL_GROUP_BY",
}


def _inherit_session_settings(monkeypatch, modes):
    """Set server session defaults on the real connection before adapter setup."""
    connect = pymysql.connect

    def session(*args, **kwargs):
        connection = connect(*args, **kwargs)
        try:
            mysql_support.query(
                connection,
                "SET SESSION sql_mode=%s, time_zone='+02:00'",
                (",".join(sorted(modes)),),
            )
            mysql_support.query(
                connection, "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED"
            )
        except BaseException:
            connection.close()
            raise
        return connection

    monkeypatch.setattr(pymysql, "connect", session)


def test_preserves_inherited_time_zone_and_strict_author_sql(rig, tmp_path, monkeypatch):
    _, config, observer = rig
    _inherit_session_settings(monkeypatch, _STRICT_SERVER_MODES)
    mysql_support.query(
        observer,
        "CREATE TABLE migr8_probe (id INT PRIMARY KEY, value INT, due DATE, "
        "seen_at DATETIME(6) DEFAULT CURRENT_TIMESTAMP(6)) ENGINE=InnoDB",
    )
    seed = _entry(tmp_path, "seed", "atomic", "INSERT INTO migr8_probe (id, value) VALUES (1, 20)")
    manifest = support.manifest(tmp_path, [seed])

    def verify_session(adapter):
        connect = adapter.connect

        def check_inherited():
            connect()
            zone, modes, isolation = adapter._query(
                "SELECT @@session.time_zone, @@session.sql_mode, @@session.transaction_isolation"
            )[0]
            assert zone == "+02:00"
            assert set(modes.split(",")) == _STRICT_SERVER_MODES
            assert isolation == "READ-COMMITTED"

        adapter.connect = check_inherited

    report = _migrate(config, manifest, adapter_hook=verify_session)
    assert report.exit_code == Exit.OK, report
    (offset,) = mysql_support.query(
        observer, "SELECT TIMESTAMPDIFF(SECOND, UTC_TIMESTAMP(6), seen_at) FROM migr8_probe"
    )[0]
    assert abs(offset - 7200) <= 30
    (engine_age,) = mysql_support.query(
        observer, "SELECT TIMESTAMPDIFF(SECOND, started_at, UTC_TIMESTAMP(6)) FROM m8_history"
    )[0]
    assert abs(engine_age) <= 30

    for sql, errno in (
        ("UPDATE migr8_probe SET value=1/0", 1365),
        ("UPDATE migr8_probe SET due='0000-00-00'", 1292),
        ("SELECT value, COUNT(*) FROM migr8_probe GROUP BY due", 1055),
    ):
        rejected = _entry(tmp_path, "rejected", "atomic", sql)
        report = _migrate(config, support.manifest(tmp_path, [seed, rejected]))
        assert report.exit_code == Exit.MIGRATION_FAILED, report
        assert str(errno) in report.message
        assert not report.connection_discarded
    assert mysql_support.query(observer, "SELECT value, due FROM migr8_probe") == ((20, None),)


def test_adds_only_missing_safety_modes_and_refuses_incompatible_modes(rig, tmp_path, monkeypatch):
    flavor, config, observer = rig
    manifest = support.manifest(tmp_path, [_entry(tmp_path, "ddl", "restartable", _CREATE)])
    with monkeypatch.context() as session:
        _inherit_session_settings(session, {"ONLY_FULL_GROUP_BY"})
        adapter = create(load(config))
        adapter.connect()
        try:
            modes, zone = adapter._query("SELECT @@session.sql_mode, @@session.time_zone")[0]
            assert set(modes.split(",")) == {
                "ONLY_FULL_GROUP_BY",
                "STRICT_TRANS_TABLES",
                "NO_ENGINE_SUBSTITUTION",
            }
            assert zone == "+02:00"
        finally:
            adapter.close()

    incompatible_modes = ["ANSI_QUOTES"]
    if flavor == "mariadb":
        incompatible_modes.extend(("NO_FIELD_OPTIONS", "MYSQL323", "MYSQL40"))
    for mode in incompatible_modes:
        with monkeypatch.context() as session:
            _inherit_session_settings(session, _STRICT_SERVER_MODES | {mode})
            report = _migrate(config, manifest)
            assert report.exit_code == Exit.USAGE, report
            assert f"unsupported sql_mode settings {mode}" in report.message
            assert _tables(observer) == set()


@pytest.mark.parametrize("no_backslash", [False, True], ids=["native-escapes", "no-backslash"])
def test_native_scalar_nested_and_batch_binds_preserve_text(
    rig, tmp_path, monkeypatch, no_backslash
):
    _, config, observer = rig
    modes = _STRICT_SERVER_MODES | ({"NO_BACKSLASH_ESCAPES"} if no_backslash else set())
    _inherit_session_settings(monkeypatch, modes)
    mysql_support.query(
        observer,
        "CREATE TABLE migr8_probe (id INT PRIMARY KEY, value VARCHAR(80)) ENGINE=InnoDB",
    )
    values = ('a"b', "O'Neil", r"C:\work", "first\nnext", "🪴")
    rows = tuple(enumerate(values, start=2))
    source = f"""
        def migrate(ctx):
            values = {values!r}
            rows = {rows!r}
            ctx.execute("INSERT INTO migr8_probe VALUES (%(id)s, %(value)s)",
                        {{"id": 1, "value": values[0]}})
            ctx.executemany("INSERT INTO migr8_probe VALUES (%s, %s)", list(rows))
            assert ctx.query("SELECT %s IN %s", (values[1], values)) == [(1,)]
            matching = "SELECT id, value FROM migr8_probe WHERE (id, value) IN %s ORDER BY id"
            assert ctx.query(matching, (rows,)) == list(rows)
    """
    manifest = support.manifest(
        tmp_path, [_entry(tmp_path, "binds", "atomic", source, language="python")]
    )
    report = _migrate(config, manifest)
    assert report.exit_code == Exit.OK, report
    assert _snapshot(observer) == ((1, values[0]), *rows)


def test_invalid_bind_shapes_fail_before_submitting_author_sql(rig, tmp_path):
    _, config, observer = rig
    mysql_support.query(observer, _CREATE)
    source = """
        from migr8.errors import UsageError

        def migrate(ctx):
            sql = "INSERT INTO migr8_probe VALUES (%s, %s)"
            try:
                ctx.executemany(sql, [(1, 20), (2, {"not": "a SQL value"})])
            except UsageError:
                pass
            else:
                raise AssertionError("nested mapping was accepted")
            assert ctx.query("SELECT COUNT(*) FROM migr8_probe") == [(0,)]
            try:
                ctx.executemany(sql, [(1, 20), (2,)])
            except UsageError:
                pass
            else:
                raise AssertionError("short positional row was accepted")
            assert ctx.query("SELECT COUNT(*) FROM migr8_probe") == [(0,)]
            ctx.execute(sql, (3, 20))
            ctx.execute("INSERT INTO migr8_probe VALUES (%(id)s, %(value)s)", {"id": 4})
    """
    manifest = support.manifest(
        tmp_path, [_entry(tmp_path, "bad-binds", "atomic", source, language="python")]
    )
    report = _migrate(config, manifest)
    assert report.exit_code == Exit.MIGRATION_FAILED, report
    assert "cannot bind MySQL-family SQL parameters" in report.message
    assert not report.connection_discarded
    assert _snapshot(observer) == ()
    assert mysql_support.query(observer, "SELECT 1 FROM m8_history") == ()


def test_aware_temporal_bind_rolls_back_atomically_and_naive_retry_uses_session_zone(
    rig, tmp_path, monkeypatch
):
    _, config, observer = rig
    _inherit_session_settings(monkeypatch, _STRICT_SERVER_MODES)
    mysql_support.query(
        observer,
        "CREATE TABLE migr8_probe (id INT PRIMARY KEY, seen_at TIMESTAMP(6)) ENGINE=InnoDB",
    )
    source = dedent("""
        from datetime import UTC, datetime

        def migrate(ctx):
            sql = "INSERT INTO migr8_probe VALUES (%s, %s)"
            ctx.execute(sql, (1, datetime(2026, 12, 8, 9)))
    """)
    aware = source + "    ctx.execute(sql, (2, datetime(2026, 12, 8, 9, tzinfo=UTC)))\n"
    entry = _entry(tmp_path, "timestamp", "atomic", aware, language="python")
    manifest = support.manifest(tmp_path, [entry])
    report = _migrate(config, manifest)
    assert report.exit_code == Exit.MIGRATION_FAILED, report
    assert "datetime and time values without tzinfo" in report.message
    assert not report.connection_discarded
    assert mysql_support.query(observer, "SELECT * FROM migr8_probe") == ()
    assert mysql_support.query(observer, "SELECT 1 FROM m8_history") == ()

    _entry(tmp_path, "timestamp", "atomic", source, language="python")
    report = _migrate(config, manifest)
    assert report.exit_code == Exit.OK, report
    mysql_support.query(observer, "SET SESSION time_zone='+00:00'")
    assert mysql_support.query(observer, "SELECT seen_at FROM migr8_probe") == (
        (datetime(2026, 12, 8, 7),),
    )
