"""Connections and bounded cleanup for the two disposable MySQL-family fixtures."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from support import write


def connect(engine: str, *, port: int | None = None):
    prefix = f"MIGR8_{engine.upper()}"
    port_value = os.environ.get(f"{prefix}_PORT")
    if port is None and port_value is None:
        pytest.skip(f"{prefix}_PORT is unset")
    import pymysql

    database = os.environ.get(f"{prefix}_DB", "migr8_test")
    if not database.startswith("migr8_test"):
        pytest.fail(f"refusing to reset database outside the {engine} test namespace")
    return pymysql.connect(
        host="127.0.0.1",
        port=port if port is not None else int(port_value),
        user=os.environ.get(f"{prefix}_USER", "migr8_test"),
        password=os.environ.get(f"{prefix}_PASSWORD", "migr8_test"),
        database=database,
        autocommit=True,
        charset="utf8mb4",
        connect_timeout=5,
        read_timeout=8,
        write_timeout=5,
        ssl_disabled=True,
    )


def query(connection, text, params=None):
    with connection.cursor() as cursor:
        cursor.execute(text, params)
        return cursor.fetchall()


def test_password(engine: str) -> str:
    return os.environ.get(f"MIGR8_{engine.upper()}_PASSWORD", "migr8_test")


def configuration(root: Path, engine: str, *, proxy_port: int | None = None) -> Path:
    prefix = f"MIGR8_{engine.upper()}"
    if proxy_port is None and f"{prefix}_PORT" not in os.environ:
        pytest.skip(f"{prefix}_PORT is unset")
    port = proxy_port if proxy_port is not None else int(os.environ[f"{prefix}_PORT"])
    database = os.environ.get(f"{prefix}_DB", "migr8_test")
    user = os.environ.get(f"{prefix}_USER", "migr8_test")
    return write(
        root / "migr8.toml",
        f"""
        [database]
        adapter = "{engine}"
        dsn = "127.0.0.1:{port}"
        user = "{user}"
        target_schema = "{database}"

        [lock]
        provider = "named"
        timeout_seconds = 0
        """,
    )


def clear(connection):
    for name in ("m8_progress", "m8_history", "m8_meta", "migr8_probe", "migr8_other"):
        query(connection, f"DROP TABLE IF EXISTS `{name}`")


def contract_config(tmp_path: Path, engine: str) -> Path:
    with connect(engine) as connection:
        clear(connection)
    return configuration(tmp_path, engine)
