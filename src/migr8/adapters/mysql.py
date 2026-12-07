"""InnoDB adapter for a single MySQL or MariaDB writer."""

from __future__ import annotations

import ipaddress
import re
import secrets
import ssl
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import struct_time

import pymysql
from pymysql.connections import Connection
from pymysql.constants.SERVER_STATUS import SERVER_STATUS_IN_TRANS
from pymysql.cursors import Cursor

from ..config import Config
from ..errors import (
    ConfigError,
    ConnectionSetupError,
    LockNotAcquiredError,
    MetadataDamagedError,
    UnsupportedCapabilityError,
    UsageError,
)
from ..manifest import Mode
from ..model import ACTIVE_INDEX, HISTORY_TABLE, META_TABLE, PROGRESS_TABLE, Snapshot
from ..sqltext import Statement, Token, TokenKind, normalize, significant_tokens
from . import metadata as md
from . import mysql_metadata as layout
from .base import (
    Adapter,
    BatchTransactionState,
    Capabilities,
    OutcomeClass,
    StatementPolicy,
    bind_params,
)

type _Parameters = tuple[object, ...] | dict[str, object] | None

_DATABASE_RE = re.compile(r"[a-z_][a-z0-9_]{0,63}\Z", re.ASCII)
_ENDPOINT_RE = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+):([0-9]{1,5})\Z", re.ASCII)
_STRICT_MODES = frozenset({"STRICT_ALL_TABLES", "STRICT_TRANS_TABLES"})
_UNSUPPORTED_SQL_MODES = frozenset(
    {"ANSI_QUOTES", "MYSQL323", "MYSQL40", "NO_FIELD_OPTIONS", "NO_KEY_OPTIONS", "NO_TABLE_OPTIONS"}
)
# PyMySQL's fallback converter stringifies unregistered types outside its
# session-aware text escaping path. Keep binds on its native paths.
_SCALAR_BIND_TYPES = frozenset(
    {type(None), bool, int, float, Decimal, date, datetime, time, timedelta, struct_time}
)
_SEQUENCE_BIND_TYPES = frozenset({tuple, list, set, frozenset})
_POLICY = StatementPolicy(
    atomic=frozenset({"SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "REPLACE"}),
    query=frozenset({"SELECT", "WITH"}),
    procedural=frozenset(),
    ddl=frozenset({"ALTER", "CREATE", "DROP"}),
    forbidden=frozenset(
        {
            "BEGIN",
            "CALL",
            "COMMIT",
            "DEALLOCATE",
            "DO",
            "EXECUTE",
            "GRANT",
            "LOAD",
            "LOCK",
            "PREPARE",
            "RELEASE",
            "RESET",
            "REVOKE",
            "ROLLBACK",
            "SAVEPOINT",
            "SET",
            "START",
            "UNLOCK",
            "USE",
            "XA",
        }
    ),
)
_SIDE_EFFECT_NAMES = frozenset(
    {
        "DUMPFILE",
        "GET_LOCK",
        "IS_FREE_LOCK",
        "IS_USED_LOCK",
        "LOAD_FILE",
        "OUTFILE",
        "RELEASE_ALL_LOCKS",
        "RELEASE_LOCK",
    }
)
# Server error packets for definite statement rejections in the supported profile.
# Unknown storage, server and transport failures stay conservative.
_REJECTED = frozenset(
    {
        1020,  # MariaDB record changed
        1044,
        1045,
        1048,
        1049,
        1050,
        1051,
        1052,
        1054,
        1055,  # ONLY_FULL_GROUP_BY
        1060,
        1061,
        1062,
        1064,
        1065,
        1067,  # invalid column default
        1071,  # key too long
        1072,
        1091,
        1093,  # target table in subquery
        1109,
        1110,
        1118,  # row too large
        1136,
        1142,
        1143,
        1146,
        1170,
        1205,
        1213,
        1215,  # invalid foreign key
        1227,
        1235,
        1241,
        1242,
        1264,
        1265,
        1267,  # incompatible collations
        1286,  # unknown storage engine
        1292,
        1305,
        1318,
        1364,
        1365,  # division by zero
        1366,
        1406,
        1451,
        1452,
        1582,
        1690,
        1792,
        1822,  # missing referenced index
        3140,  # invalid JSON
        3819,
        4025,
    }
)
_DEADLOCK = 1213
_MISSING_SAVEPOINT = 1305
_COMMIT = "COMMIT AND NO CHAIN NO RELEASE"
_ROLLBACK = "ROLLBACK AND NO CHAIN NO RELEASE"


def _endpoint(value: str | None) -> tuple[str, int]:
    match = _ENDPOINT_RE.fullmatch(value or "")
    if not match or not 1 <= int(match[2]) <= 65535:
        raise ConfigError("database.dsn must be host:port or [IPv6-address]:port")
    host = match[1]
    if host.startswith("["):
        try:
            host = str(ipaddress.IPv6Address(host[1:-1]))
        except ipaddress.AddressValueError as exc:
            raise ConfigError("database.dsn contains an invalid IPv6 address") from exc
    return host, int(match[2])


def _error_number(exc: BaseException) -> int | None:
    if isinstance(exc, pymysql.MySQLError) and exc.args and isinstance(exc.args[0], int):
        return exc.args[0]
    return None


def _check_bind_value(value: object) -> None:
    if isinstance(value, (datetime, time)) and value.tzinfo is not None:
        raise UsageError("MySQL-family binds require datetime and time values without tzinfo")
    if isinstance(value, (str, bytes, bytearray)) or type(value) in _SCALAR_BIND_TYPES:
        return
    if isinstance(value, (tuple, list, set, frozenset)) and type(value) in _SEQUENCE_BIND_TYPES:
        for item in value:
            _check_bind_value(item)
        return
    raise UsageError(f"unsupported MySQL-family bind value type {type(value).__name__}")


def _metadata_value(value: object) -> object:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC)
    return value


def _word_path(tokens: list[Token]) -> tuple[str, ...]:
    return tuple(token.upper if token.kind is TokenKind.WORD else token.text for token in tokens)


def _top_level(tokens: list[Token]) -> list[Token]:
    depth = 0
    top: list[Token] = []
    for token in tokens:
        if token.kind is TokenKind.PUNCT and token.text == ")":
            depth -= 1
        if depth == 0:
            top.append(token)
        if token.kind is TokenKind.PUNCT and token.text == "(":
            depth += 1
    return top


def _is_name(token: Token) -> bool:
    return token.kind in (TokenKind.WORD, TokenKind.QUOTED_IDENT)


def _admit_table_ddl(statement: Statement, tokens: list[Token]) -> None:
    top = _top_level(tokens)
    words = _word_path(top)
    prefix = words[:2]
    if prefix == ("CREATE", "TABLE"):
        index = 5 if words[2:5] == ("IF", "NOT", "EXISTS") else 2
        if (
            len(top) > index + 2
            and _is_name(top[index])
            and words[index + 1 : index + 3] == ("(", ")")
        ):
            options = words[index + 3 :]
            if options in ((), ("ENGINE", "=", "INNODB"), ("ENGINE", "INNODB")):
                return
        raise UsageError("CREATE TABLE requires a column list and permits only ENGINE=InnoDB")
    if prefix == ("ALTER", "TABLE"):
        if (
            len(top) > 5
            and _is_name(top[2])
            and words[3:5] == ("ADD", "COLUMN")
            and "," not in words
        ):
            return
        raise UsageError("ALTER TABLE supports one ADD COLUMN clause")
    if prefix == ("DROP", "TABLE"):
        index = 4 if words[2:4] == ("IF", "EXISTS") else 2
        if len(top) == index + 1 and _is_name(top[index]):
            return
        raise UsageError("DROP TABLE supports one table name")
    index_words = (("CREATE", "INDEX"), ("CREATE", "UNIQUE", "INDEX"), ("DROP", "INDEX"))
    for form in index_words:
        index = len(form)
        if (
            words[:index] == form
            and len(top) >= index + 3
            and _is_name(top[index])
            and words[index + 1] == "ON"
            and _is_name(top[index + 2])
        ):
            suffix = words[index + 3 :]
            if suffix == (() if form[0] == "DROP" else ("(", ")")):
                return
    raise UsageError(
        f"{statement.first_token} is not in the supported table and index DDL allow-list"
    )


class MysqlAdapter(Adapter):
    """Use one physical session for the namespace lock and the entire run."""

    name = "mysql"
    driver_error = pymysql.MySQLError
    guards_atomic_calls = True
    paramstyle = "pyformat"
    now_expression = "UTC_TIMESTAMP(6)"
    quote_char = "`"

    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self._host, self._port = _endpoint(config.dsn)
        if (
            not config.user
            or not config.target_schema
            or not _DATABASE_RE.fullmatch(config.target_schema)
        ):
            raise ConfigError(
                "database.user and a lowercase ASCII database.target_schema are required"
            )
        if config.database_path is not None:
            raise ConfigError(f"database.path is unsupported for {self.name}")
        self._user = config.user
        self._schema = config.target_schema
        self.metadata_schema = self._schema
        options = config.options.get(self.name, {})
        if not isinstance(options, dict) or set(options) - {"tls_ca"}:
            raise ConfigError(f"[{self.name}] only supports tls_ca")
        ca = options.get("tls_ca")
        self._tls_ca: Path | None = None
        if ca is not None:
            if not isinstance(ca, str) or not ca:
                raise ConfigError(f"{self.name}.tls_ca must be a nonempty CA bundle path")
            self._tls_ca = (config.path.parent if config.path else Path.cwd()) / ca
        elif self._host not in {"127.0.0.1", "::1"}:
            raise ConfigError(f"{self.name}.tls_ca is required for a non-loopback address")

        lock = config.lock
        if lock.provider not in {"", "named"} or lock.id is not None or lock.package is not None:
            raise ConfigError(
                f"{self.name} requires lock.provider = 'named' without lock.id or lock.package"
            )
        if not 0 <= lock.timeout_seconds <= 3600:
            raise ConfigError("lock.timeout_seconds must be in 0..3600")
        self._lock_timeout = lock.timeout_seconds
        self._lock_name = sha256(f"migr8 namespace\0{self._schema}".encode()).hexdigest()
        self._conn: Connection[Cursor] | None = None
        self._lock_held = False
        self._marker: str | None = None
        self._identity: str | None = None
        self._deadlock = False
        self._banner = "not connected"
        self._session: str | None = None

    def capabilities(self) -> Capabilities:
        return Capabilities(
            adapter=self.name,
            transactional_ddl_in_atomic=False,
            oracle_style_required_objects=False,
            database_backed_lock=True,
            transaction_identity_tripwire=True,
            notes=(
                "The named lock is held by one session on a single writer.",
                "Atomic work and restartable batches use InnoDB and private savepoints.",
                "Supported table and index DDL runs outside transactions in restartable mode.",
                f"Server {self._banner}.",
            ),
        )

    def normalized_namespace(self) -> str:
        return self._schema

    def server_description(self) -> str:
        return self._banner

    def lock_binding(self) -> str:
        return f"named:{self._lock_name}"

    def session_identity(self) -> str | None:
        return self._session

    def connect(self) -> None:
        password = self.config.password()
        if password is None:
            raise ConfigError(f"set MIGR8_PASSWORD for the {self.name} connection")
        tls = None
        if self._tls_ca is not None:
            try:
                tls = ssl.create_default_context(cafile=str(self._tls_ca))
            except (OSError, ssl.SSLError) as exc:
                raise ConfigError(f"cannot load the {self.name} TLS CA bundle") from exc
        try:
            self._conn = pymysql.connect(
                host=self._host,
                port=self._port,
                user=self._user,
                password=password,
                database=self._schema,
                charset="utf8mb4",
                autocommit=True,
                cursorclass=Cursor,
                ssl=tls,
                ssl_disabled=tls is None,
                local_infile=False,
                connect_timeout=10,
                write_timeout=30,
            )
            self._configure_session()
        except pymysql.Error as exc:
            self.discard()
            raise self.setup_error(exc, f"opening the {self.name} session") from exc
        except BaseException:
            self.discard()
            raise

    def _configure_session(self) -> None:
        banner, database, session, flush, log_bin, sync_binlog, rollback_on_timeout = self._query(
            "SELECT VERSION(), DATABASE(), CONNECTION_ID(), @@innodb_flush_log_at_trx_commit, "
            "@@log_bin, @@sync_binlog, @@innodb_rollback_on_timeout"
        )[0]
        if self.name == "mariadb":
            supported = bool(re.match(r"11\.8\.\d+.*MariaDB", banner, re.IGNORECASE))
        else:
            supported = bool(re.match(r"8\.4\.\d+", banner)) and "mariadb" not in banner.lower()
        if not supported:
            raise ConnectionSetupError(f"unsupported {self.name} server version {banner!r}")
        if database != self._schema:
            raise ConnectionSetupError(f"database selection did not resolve to {self._schema!r}")
        if flush != 1 or (log_bin and sync_binlog != 1):
            raise ConnectionSetupError(
                "InnoDB durability requires innodb_flush_log_at_trx_commit=1 "
                "and sync_binlog=1 when the binary log is enabled"
            )
        if rollback_on_timeout:
            raise ConnectionSetupError(
                "the supported profile requires innodb_rollback_on_timeout=OFF"
            )
        (inherited,) = self._query("SELECT @@session.sql_mode")[0]
        modes = set(inherited.split(",")) - {""}
        unsupported = modes & _UNSUPPORTED_SQL_MODES
        if unsupported:
            names = ", ".join(sorted(unsupported))
            raise ConnectionSetupError(
                f"unsupported sql_mode settings {names}. The adapter requires standard "
                "MySQL string quoting and complete SHOW CREATE TABLE definitions."
            )
        required = modes | {"NO_ENGINE_SUBSTITUTION"}
        if not modes & _STRICT_MODES:
            required.add("STRICT_TRANS_TABLES")
        if required != modes:
            self._query("SET SESSION sql_mode=%s", (",".join(sorted(required)),))
        self._query(
            "SET SESSION default_storage_engine='InnoDB', foreign_key_checks=1, "
            "unique_checks=1, sql_quote_show_create=1"
        )
        if self.name == "mariadb":
            self._query("SET SESSION check_constraint_checks=1")
            if not self._query("SELECT @@session.check_constraint_checks")[0][0]:
                raise ConnectionSetupError("MariaDB CHECK constraint enforcement is disabled")
        mode, engine, fk, unique, quote_create = self._query(
            "SELECT @@session.sql_mode, @@session.default_storage_engine, "
            "@@session.foreign_key_checks, "
            "@@session.unique_checks, @@session.sql_quote_show_create"
        )[0]
        if (
            set(mode.split(",")) != required
            or engine.lower() != "innodb"
            or (fk, unique, quote_create) != (1, 1, 1)
        ):
            raise ConnectionSetupError(
                "the server did not apply the required InnoDB session settings"
            )
        if (
            self._tls_ca is not None
            and not self._query("SHOW SESSION STATUS LIKE 'Ssl_cipher'")[0][1]
        ):
            raise ConnectionSetupError("the connection did not negotiate TLS")
        self._banner = banner
        self._session = str(session)

    @property
    def _db(self) -> Connection[Cursor]:
        if self._conn is None:
            raise ConnectionSetupError(f"the {self.name} session is not connected")
        return self._conn

    @property
    def connection_held(self) -> bool:
        return self._conn is not None

    def discard(self) -> None:
        conn, self._conn = self._conn, None
        self._lock_held = False
        self._engine_transaction = False
        self._forget_transaction()
        if conn is not None and conn.open:
            conn.close()

    def close(self) -> None:
        try:
            if self.latch is not None and self.latch.unknown:
                return
            if self._conn is not None and self._conn.open:
                if self._engine_transaction or self._has_open_transaction():
                    self.rollback()
                if self._lock_held:
                    self.release_lock()
        finally:
            self.discard()

    def acquire_lock(self) -> None:
        if self._lock_held:
            raise UsageError("the named lock is already held by this session")
        try:
            result = self._query("SELECT GET_LOCK(%s, %s)", (self._lock_name, self._lock_timeout))[
                0
            ][0]
        except pymysql.Error as exc:
            raise self.setup_error(exc, "acquiring the named lock") from exc
        if result == 0:
            raise LockNotAcquiredError("another session holds the namespace lock", phase="lock")
        if result != 1:
            raise ConnectionSetupError(
                "the server did not grant or time out acquiring the named lock"
            )
        self._lock_held = True

    def release_lock(self) -> None:
        if not self._lock_held:
            return
        result = self._query("SELECT RELEASE_LOCK(%s)", (self._lock_name,))[0][0]
        self._lock_held = False
        if result != 1:
            raise ConnectionSetupError("the owning session could not release the namespace lock")

    def _probe_session_liveness(self, db_session: str | None) -> tuple[str, str]:
        holder = self._query("SELECT IS_USED_LOCK(%s)", (self._lock_name,))[0][0]
        if holder is None:
            return "unknown", "no session holds the namespace lock"
        if str(holder) == db_session:
            return "unknown", "a connection with the recorded ID holds the namespace lock"
        return "unknown", "a different connection ID holds the namespace lock"

    def is_contention(self, exc: BaseException) -> bool:
        return _error_number(exc) == 3058

    def classify_exception(self, exc: BaseException) -> OutcomeClass:
        if _error_number(exc) in _REJECTED and getattr(exc, "sqlstate", None):
            return OutcomeClass.SERVER_REJECTION
        return OutcomeClass.COMMUNICATION_FAILURE

    def error_code(self, exc: BaseException) -> str | None:
        code = _error_number(exc)
        return None if code is None else f"{self.name.upper()} {code}"

    def _note_statement_failure(self, exc: pymysql.Error) -> None:
        if _error_number(exc) == _DEADLOCK and getattr(exc, "sqlstate", None) == "40001":
            self._deadlock = True

    @staticmethod
    def _bound_sql(cursor: Cursor, text: str, params: _Parameters) -> str:
        try:
            for value in params.values() if isinstance(params, dict) else params or ():
                _check_bind_value(value)
            bound = cursor.mogrify(text, params)
            bound.encode("utf-8")
        except (KeyError, RecursionError, TypeError, ValueError, pymysql.ProgrammingError) as exc:
            raise UsageError("cannot bind MySQL-family SQL parameters") from exc
        return bound

    def _submit(self, cursor: Cursor, text: str, params: _Parameters) -> None:
        bound = self._bound_sql(cursor, text, params)
        try:
            cursor.execute(bound)
        except pymysql.Error as exc:
            self._note_statement_failure(exc)
            raise

    def _query(self, text: str, params: _Parameters = None) -> list[tuple]:
        with self._db.cursor() as cursor:
            self._submit(cursor, text, params)
            return list(cursor.fetchall())

    def _run(self, text: str, params: object | None) -> Cursor:
        cursor = self._db.cursor()
        self._submit(cursor, text, bind_params(params, empty=None))
        return cursor

    def execute(self, statement: Statement, params: object | None) -> int:
        with self._run(statement.text, params) as cursor:
            return max(cursor.rowcount, 0)

    def query(self, statement: Statement, params: object | None) -> list[tuple]:
        with self._run(statement.text, params) as cursor:
            return list(cursor.fetchall())

    def executemany(self, statement: Statement, parameter_sets: list[object]) -> int:
        if statement.first_token not in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            raise UsageError(
                "executemany() requires an INSERT, UPDATE, DELETE or REPLACE statement"
            )
        with self._db.cursor() as cursor:
            parameters = [bind_params(params, empty=()) for params in parameter_sets]
            # Detect local conversion failures before any batch can reach the server.
            for params in parameters:
                self._bound_sql(cursor, statement.text, params)
            try:
                cursor.executemany(statement.text, parameters)
            except pymysql.Error as exc:
                self._note_statement_failure(exc)
                raise
            return max(cursor.rowcount, 0)

    def execute_ddl(self, statement: Statement) -> None:
        self._query(statement.text)

    def _metadata_execute(self, sql: str, params: Mapping[str, object]) -> int:
        with self._db.cursor() as cursor:
            self._submit(cursor, sql, dict(params) if params else None)
            return max(cursor.rowcount, 0)

    def _metadata_query(self, sql: str, params: Mapping[str, object]) -> list[tuple]:
        try:
            return [
                tuple(_metadata_value(item) for item in row)
                for row in self._query(sql, dict(params) if params else None)
            ]
        except UnicodeDecodeError as exc:
            raise MetadataDamagedError("a metadata identity or progress key is not UTF-8") from exc

    def _progress_upsert_sql(self) -> str:
        progress = self.metadata_name(PROGRESS_TABLE)
        columns = self._columns("migration_id", "prog_key", "prog_value", "updated_at")
        return (
            f"INSERT INTO {progress} ({columns}) "
            "VALUES (:migration_id, :prog_key, :prog_value, {now}) "
            f"ON DUPLICATE KEY UPDATE {self.metadata_column('prog_value')} = :prog_value, "
            f"{self.metadata_column('updated_at')} = {{now}}"
        )

    def _forget_transaction(self) -> None:
        self._marker = None
        self._identity = None
        self._deadlock = False

    def _do_begin(self) -> None:
        self._forget_transaction()
        self._query("START TRANSACTION")
        if not self._has_open_transaction():
            raise ConnectionSetupError("the server did not enter the requested transaction")

    def _do_commit(self) -> None:
        self._query(_COMMIT)
        self._forget_transaction()

    def _do_rollback(self) -> None:
        self._query(_ROLLBACK)
        self._forget_transaction()

    def _has_open_transaction(self) -> bool:
        return bool((getattr(self._db, "server_status", 0) or 0) & SERVER_STATUS_IN_TRANS)

    def _install_savepoint(self) -> None:
        marker = "migr8_" + secrets.token_hex(16)
        self._query(f"SAVEPOINT {marker}")
        self._marker = marker if self._has_open_transaction() else None

    def _establish_transaction_identity(self) -> str:
        self._install_savepoint()
        identity = self._marker
        if identity is None:
            raise ConnectionSetupError("the server did not establish a transaction savepoint")
        self._identity = identity
        return identity

    def _check_savepoint(self) -> BatchTransactionState:
        if self._marker is None:
            return BatchTransactionState.ENDED
        try:
            self._query(f"RELEASE SAVEPOINT {self._marker}")
        except pymysql.Error as exc:
            if (
                _error_number(exc) != _MISSING_SAVEPOINT
                or getattr(exc, "sqlstate", None) != "42000"
            ):
                raise
            self._marker = None
            if self._deadlock:
                return BatchTransactionState.ROLLED_BACK
            return BatchTransactionState.ENDED
        self._marker = None
        self._install_savepoint()
        return (
            BatchTransactionState.OPEN if self._marker is not None else BatchTransactionState.ENDED
        )

    def batch_transaction_state(self) -> BatchTransactionState:
        result = self._guard_metadata(
            self._check_savepoint,
            operation="checking transaction savepoint",
            phase="transaction_identity",
        )
        assert isinstance(result, BatchTransactionState)
        return result

    def _read_transaction_identity(self) -> str | None:
        return self._identity if self._check_savepoint() is BatchTransactionState.OPEN else None

    def normalize_sql(self, text: str) -> Statement:
        return normalize(text, mysql=True)

    @property
    def statement_policy(self) -> StatementPolicy:
        return _POLICY

    def _extra_statement_checks(self, statement: Statement, *, mode: Mode, in_batch: bool) -> None:
        tokens = significant_tokens(statement.text, mysql=True)
        if any(token.kind is TokenKind.PUNCT and token.text == "." for token in tokens):
            raise UsageError("qualified names are unsupported in MySQL-family migration SQL")
        if any(token.kind is TokenKind.PUNCT and token.text == "@" for token in tokens):
            raise UsageError("SQL variable references and assignments are unsupported")
        if statement.names & _SIDE_EFFECT_NAMES:
            raise UsageError("server file access and user-lock functions are unsupported")
        if statement.lead[:2] in (("INSERT", "DELAYED"), ("REPLACE", "DELAYED")):
            raise UsageError("delayed writes are unsupported")
        verb = statement.cte_verb if statement.first_token == "WITH" else statement.first_token
        if statement.first_token == "WITH" and (verb != "SELECT" or statement.cte_body_verbs):
            raise UsageError("the MySQL-family adapter supports WITH only for queries")
        syntax_words = {token.upper for token in tokens if token.kind is TokenKind.WORD}
        if verb == "SELECT" and "INTO" in syntax_words:
            raise UsageError("SELECT INTO is unsupported")
        if statement.first_token in _POLICY.ddl and mode is Mode.RESTARTABLE and not in_batch:
            _admit_table_ddl(statement, tokens)

    def prepare_storage(self) -> None:
        self._guard_metadata(
            self._verify_storage, operation="verifying InnoDB storage", phase="metadata_inspection"
        )

    def _verify_storage(self) -> None:
        rows = self._query(
            "SELECT TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=%s AND (TABLE_TYPE <> 'BASE TABLE' OR ENGINE <> 'InnoDB')",
            (self._schema,),
        )
        if rows:
            raise UnsupportedCapabilityError(
                f"the database contains non-InnoDB base objects: {[r[0] for r in rows]}"
            )
        for catalog, schema_column in (
            ("TRIGGERS", "TRIGGER_SCHEMA"),
            ("ROUTINES", "ROUTINE_SCHEMA"),
            ("EVENTS", "EVENT_SCHEMA"),
        ):
            if self._query(
                f"SELECT 1 FROM information_schema.{catalog} WHERE {schema_column}=%s LIMIT 1",
                (self._schema,),
            ):
                raise UnsupportedCapabilityError(
                    f"the database contains unsupported {catalog.lower()}"
                )
        if self._query(
            "SELECT 1 FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE (TABLE_SCHEMA=%s AND REFERENCED_TABLE_SCHEMA<>%s) OR "
            "(REFERENCED_TABLE_SCHEMA=%s AND TABLE_SCHEMA<>%s) LIMIT 1",
            (self._schema,) * 4,
        ):
            raise UnsupportedCapabilityError("foreign keys between databases are unsupported")

    def _objects_present(self) -> set[str]:
        present = {
            row[0]
            for row in self._query(
                "SELECT TABLE_NAME FROM information_schema.TABLES "
                "WHERE BINARY TABLE_SCHEMA=%s AND BINARY TABLE_NAME IN (%s,%s,%s)",
                (self._schema, HISTORY_TABLE, PROGRESS_TABLE, META_TABLE),
            )
        }
        if HISTORY_TABLE in present and self._query(
            "SELECT 1 FROM information_schema.STATISTICS "
            "WHERE BINARY TABLE_SCHEMA=%s AND BINARY TABLE_NAME=%s AND INDEX_NAME=%s",
            (self._schema, HISTORY_TABLE, ACTIVE_INDEX),
        ):
            present.add(ACTIVE_INDEX)
        return present

    def _create_metadata_object(self, name: str) -> None:
        self._query(
            layout.DDL[name].format(
                history=self.metadata_name(HISTORY_TABLE),
                progress=self.metadata_name(PROGRESS_TABLE),
                meta=self.metadata_name(META_TABLE),
                index=self.quoted(ACTIVE_INDEX),
            )
        )

    def _definition_problems(self, present: set[str]) -> list[str]:
        problems: list[str] = []
        for table in sorted(present - {ACTIVE_INDEX}):
            rows = self._query(f"SHOW CREATE TABLE {self.metadata_name(table)}")
            expected = layout.definition(self.name, table, has_active_index=ACTIVE_INDEX in present)
            actual = layout.canonical(rows[0][1]) if rows else None
            if actual is None or actual != layout.canonical(expected):
                problems.append(f"{table} physical definition does not match the supported layout")
        return problems

    def _read_snapshot(self, consistent: bool) -> Snapshot:
        opened = consistent and not self._has_open_transaction()
        if opened:
            self._query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            self._query("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        try:
            history = tuple(
                md.history_row(row, md.parse_iso_timestamp)
                for row in self._fetch(
                    f"SELECT {self._columns(*md.HISTORY_COLUMNS)} "
                    f"FROM {self.metadata_name(HISTORY_TABLE)} "
                    f"ORDER BY {self.metadata_column('seq')}",
                    {},
                )
            )
            progress = tuple(
                md.progress_row(row, md.parse_iso_timestamp)
                for row in self._fetch(
                    f"SELECT {self._columns(*md.PROGRESS_COLUMNS)} "
                    f"FROM {self.metadata_name(PROGRESS_TABLE)} "
                    f"ORDER BY {self._columns('migration_id', 'prog_key')}",
                    {},
                )
            )
            meta, _ = self._read_meta()
        except BaseException as exc:
            if (
                opened
                and isinstance(exc, Exception)
                and self._db.open
                and (self.latch is None or not self.latch.unknown)
                and self.classify_exception(exc) is OutcomeClass.SERVER_REJECTION
            ):
                self._query(_ROLLBACK)
            raise
        if opened:
            self._query(_COMMIT)
        return Snapshot(history=history, progress=progress, meta=meta)


class MariadbAdapter(MysqlAdapter):
    name = "mariadb"
