"""The Python migration facade (spec Section 9.2).

The driver connection, cursors and commit methods are not exposed.  Migration
code is trusted; the engine's safeguards catch honest mistakes and do not prove
arbitrary effects safe.

The atomic and restartable facades are separate classes, so ``ctx.transaction``
and ``ctx.ddl`` are absent from an atomic migration rather than present and
raising.
"""

from __future__ import annotations

import logging
from typing import Literal

from .adapters.base import Adapter, BatchTransactionState, Boundary
from .diagnostics import RunLog
from .errors import (
    ContractViolationError,
    MigrationFailedError,
    UnknownOutcomeError,
    UsageError,
)
from .latch import LatchState, RunLatch
from .manifest import Mode
from .model import PROGRESS_KEY_MAX_CHARS, PROGRESS_VALUE_MAX_BYTES, CapturedUnit
from .paths import check_relative_path
from .testing import hooks

LOGGER = logging.getLogger("migr8.migration")

#: What a contract violation inside a batch leaves behind.
BATCH_VIOLATION_OUTCOME = "The batch was not committed and the migration remains ACTIVE."


def batch_rolled_back(latch: RunLatch, *, migration_id: str, before: str) -> MigrationFailedError:
    """Latch and return the failure for a batch whose transaction the database rolled back.

    *before* completes "before ...": the refused call, or the end of the batch.
    The latch keeps an author who catches the failure from completing the
    migration without the batch (spec Section 7.2).
    """
    return latch.latch_failure(
        MigrationFailedError(
            f"the database rolled the batch transaction back before {before}; the batch is "
            "not committed",
            phase="restartable_batch",
            migration_id=migration_id,
        )
    )


def transaction_violation(
    latch: RunLatch, *, migration_id: str, detail: str, outcome: str, phase: str
) -> ContractViolationError:
    """Latch and return a detected transaction-contract violation (spec Section 5.1).

    Atomic migrations and restartable batches report through this one message,
    so both carry the same remediation warning: the check cannot undo work a
    hidden commit already made durable.
    """
    return latch.latch_violation(
        ContractViolationError(
            f"migration {migration_id!r} broke its transaction: {detail}. {outcome} "
            "Durable effects of the migration may require manual remediation.",
            phase=phase,
            migration_id=migration_id,
        )
    )


def check_atomic_continuity(
    adapter: Adapter, latch: RunLatch, *, migration_id: str, before: str
) -> None:
    if not adapter.guards_atomic_calls:
        return
    state = adapter.batch_transaction_state()
    if state is BatchTransactionState.ROLLED_BACK:
        raise latch.latch_failure(
            MigrationFailedError(
                f"the database rolled back the atomic transaction before {before}",
                phase="migration_execution",
                migration_id=migration_id,
            )
        )
    if state is BatchTransactionState.ENDED:
        raise transaction_violation(
            latch,
            migration_id=migration_id,
            detail=f"the atomic transaction ended before {before}",
            outcome="No success row was written.",
            phase="transaction_identity",
        )


def check_transaction_identity(
    adapter: Adapter,
    latch: RunLatch,
    established: str | None,
    *,
    migration_id: str,
    scope: str,
    outcome: str,
) -> None:
    """Raise a latched violation when the transaction identity has changed.

    *established* is what :meth:`Adapter.establish_transaction_identity`
    returned after ``begin``; ``None`` means the adapter states a different
    enforcement boundary and there is nothing to compare.  *scope* names the
    transaction in the message: ``"atomic"`` or ``"batch"``.
    """
    if established is None:
        return
    current = adapter.read_transaction_identity()
    if current == established:
        return
    now = "no transaction is open" if current is None else f"the identity is now {current!r}"
    raise transaction_violation(
        latch,
        migration_id=migration_id,
        detail=f"the {scope} transaction was established as {established!r} but {now}",
        outcome=outcome,
        phase="transaction_identity",
    )


class _BaseContext:
    """Members available in every execution mode."""

    def __init__(
        self,
        *,
        adapter: Adapter,
        unit: CapturedUnit,
        latch: RunLatch,
        attempt: int | None,
        run_log: RunLog,
    ) -> None:
        self._adapter = adapter
        self._unit = unit
        self._latch = latch
        self._attempt = attempt
        self._log = run_log
        self._in_batch = False

    # --- identity ---------------------------------------------------------------------------------

    @property
    def migration_id(self) -> str:
        return self._unit.id

    @property
    def attempt(self) -> int | None:
        return self._attempt

    # --- internals --------------------------------------------------------------------------------

    @property
    def _mode(self) -> Mode:
        return self._unit.mode

    def _admit_call(self, operation: str) -> None:
        """Refuse a facade call after a latched failure or inside an ended batch.

        A batch's transaction can end inside a statement while the author
        catches the statement error: SQLite rolls it back for ``INSERT OR
        ROLLBACK``, and an Oracle PL/SQL block can commit.  Every later
        statement and checkpoint would then autocommit on its own, so the call
        is refused before it is sent (spec Section 5.2).  A rollback latches a
        failed batch (exit 3); a commit, or an end the adapter cannot attribute,
        latches a contract violation (exit 8).
        """
        self._latch.check()
        if self._mode is Mode.ATOMIC:
            check_atomic_continuity(
                self._adapter, self._latch, migration_id=self.migration_id, before=operation
            )
        if not self._in_batch:
            return
        state = self._adapter.batch_transaction_state()
        if state is BatchTransactionState.ROLLED_BACK:
            raise batch_rolled_back(self._latch, migration_id=self.migration_id, before=operation)
        if state is BatchTransactionState.ENDED:
            raise transaction_violation(
                self._latch,
                migration_id=self.migration_id,
                detail=f"the batch transaction ended before {operation} inside the batch",
                outcome=BATCH_VIOLATION_OUTCOME,
                phase="restartable_batch",
            )

    def _prepare(self, sql: str, operation: str):
        self._admit_call(operation)
        statement = self._adapter.normalize_sql(sql)
        self._adapter.admit_statement(statement, mode=self._mode, in_batch=self._in_batch)
        return statement

    def _guard_call(
        self,
        operation: str,
        func,
        *args,
        phase: str = "migration_execution",
        commit_capable: bool | None = None,
    ):
        """Submit one facade call through the adapter's operation guard.

        ``commit_capable`` defaults to the execution context rather than to the
        statement: in atomic mode and inside a batch the engine owns the
        transaction, while a call made in restartable mode outside a batch may
        be a procedural block that commits its own work.
        """
        if commit_capable is None:
            commit_capable = self._mode is Mode.RESTARTABLE and not self._in_batch
        return self._adapter.guarded(
            func,
            *args,
            operation=operation,
            phase=phase,
            migration_id=self.migration_id,
            commit_capable=commit_capable,
        )

    @property
    def batch_open(self) -> bool:
        """True when a batch was entered and never exited.

        Always False in atomic mode, which has no batches; the engine's
        post-return check can therefore ask any context.
        """
        return False

    # --- SQL --------------------------------------------------------------------------------------

    def execute(self, sql: str, params: object | None = None) -> int:
        """Execute one statement.  Returns the affected-row count for supported DML."""
        statement = self._prepare(sql, "ctx.execute()")
        return self._guard_call("execute", self._adapter.execute, statement, params)

    def executemany(self, sql: str, parameter_sets: list[object]) -> int:
        """Execute supported DML over parameter sets; returns the total row count.

        Per-row error continuation is disabled: the first error raises.
        """
        if not isinstance(parameter_sets, list):
            parameter_sets = list(parameter_sets)
        statement = self._prepare(sql, "ctx.executemany()")
        if not parameter_sets:
            return 0
        return self._guard_call("executemany", self._adapter.executemany, statement, parameter_sets)

    def query(self, sql: str, params: object | None = None) -> list[tuple]:
        """Execute one query and return a list of tuples in selected-column order."""
        statement = self._prepare(sql, "ctx.query()")
        return self._guard_call("query", self._adapter.query, statement, params)

    # --- unit-local files -------------------------------------------------------------------------

    def sql(self, relative_path: str) -> str:
        """Read text from a regular SQL file inside this migration's staged unit."""
        self._admit_call("ctx.sql()")
        check_relative_path(relative_path, what=f"ctx.sql() path for {self.migration_id!r}")
        root = self._unit.source_dir
        candidate = (root / relative_path).resolve(strict=False)
        if root.resolve(strict=False) not in candidate.parents:
            raise UsageError(
                f"ctx.sql({relative_path!r}) escapes the unit of {self.migration_id!r}"
            )
        if relative_path not in self._unit.relpaths:
            raise UsageError(
                f"ctx.sql({relative_path!r}) is not a fingerprinted file of {self.migration_id!r}"
            )
        if candidate.is_symlink() or not candidate.is_file():
            raise UsageError(f"ctx.sql({relative_path!r}) is not a regular file in the staged unit")
        return candidate.read_text(encoding="utf-8")

    # --- logging ----------------------------------------------------------------------------------

    def log(self, message: str, **fields: object) -> None:
        """Structured log line correlated with this run and migration.

        The line goes to the same event log as the engine's own events, so an
        author's progress notes interleave with the phases around them. Fields
        are the author's choice and the author's responsibility: do not pass
        credentials or sensitive bind values.
        """
        self._log.event(
            "migration_log",
            migration=self.migration_id,
            attempt=self._attempt,
            message=message,
            **fields,
        )


class AtomicContext(_BaseContext):
    """Atomic mode: one engine-owned transaction, no batch and no DDL.

    ``transaction`` and ``ddl`` are intentionally absent rather than present and
    raising, so author code cannot reach for them at all.
    """


class ProgressFacade:
    """The transactional progress store (spec Sections 8.2 and 9.2)."""

    __slots__ = ("_context",)

    def __init__(self, context: RestartableContext) -> None:
        self._context = context

    def get(self, key: str, default: str | None = None) -> str | None:
        ctx = self._context
        ctx._admit_call("ctx.progress.get()")
        _check_progress_key(key)
        value = ctx._guard_call(
            "progress_get",
            ctx._adapter.progress_get,
            ctx.migration_id,
            key,
            commit_capable=False,
        )
        return default if value is None else value

    def set(self, key: str, value: str) -> None:
        """Write a checkpoint inside the current batch transaction.

        Never commits independently: the write is part of the batch and becomes
        durable with it.
        """
        ctx = self._context
        ctx._admit_call("ctx.progress.set()")
        _check_progress_key(key)
        _check_progress_value(value)
        if not ctx._in_batch:
            raise UsageError(
                "ctx.progress.set() is only available inside a ctx.transaction() block, so a "
                "checkpoint always commits with the batch it describes",
                migration_id=ctx.migration_id,
            )
        ctx._guard_call(
            "progress_set",
            ctx._adapter.progress_set,
            ctx.migration_id,
            key,
            value,
            commit_capable=False,
        )


def _check_progress_key(key: str) -> None:
    if not isinstance(key, str) or not key:
        raise UsageError("progress keys must be non-empty strings")
    if len(key) > PROGRESS_KEY_MAX_CHARS:
        raise UsageError(f"progress key exceeds {PROGRESS_KEY_MAX_CHARS} characters: {len(key)}")
    if not key.isascii():
        raise UsageError(f"progress key {key!r} must be ASCII")


def _check_progress_value(value: str) -> None:
    if not isinstance(value, str) or not value:
        raise UsageError(
            "progress values must be non-empty strings; the empty string is rejected so "
            "Oracle's empty-string/NULL handling cannot change this API"
        )
    size = len(value.encode("utf-8"))
    if size > PROGRESS_VALUE_MAX_BYTES:
        raise UsageError(f"progress value exceeds {PROGRESS_VALUE_MAX_BYTES} UTF-8 bytes: {size}")


class _BatchContext:
    """One batch transaction, as an explicit object rather than a generator.

    Using a real context manager keeps "entered but never exited" observable:
    a generator-based version would be closed non-deterministically by garbage
    collection, which would hide exactly the contract breach the engine must
    report.
    """

    __slots__ = ("_identity", "_owner")

    def __init__(self, owner: RestartableContext) -> None:
        self._owner = owner
        self._identity: str | None = None

    def __enter__(self) -> RestartableContext:
        owner = self._owner
        owner._latch.check()
        if owner._in_batch:
            raise UsageError(
                "ctx.transaction() blocks do not nest", migration_id=owner.migration_id
            )
        if owner._adapter.has_open_transaction():
            raise UsageError(
                "a transaction is already open when entering ctx.transaction(); the batch "
                "must own its transaction",
                migration_id=owner.migration_id,
            )
        owner._adapter.begin()
        try:
            self._identity = owner._adapter.establish_transaction_identity()
        except UnknownOutcomeError:
            raise
        except Exception:
            owner._rollback_batch()
            raise
        owner._in_batch = True
        owner._open_batch = self
        return owner

    def __exit__(self, exc_type: object, exc: object, tb: object) -> Literal[False]:
        owner = self._owner
        owner._in_batch = False
        owner._open_batch = None
        owner._finish_batch(self._identity, failed=exc_type is not None)
        return False


class RestartableContext(_BaseContext):
    """Restartable mode: explicit batches, supported DDL, and the progress store."""

    def __init__(
        self,
        *,
        adapter: Adapter,
        unit: CapturedUnit,
        latch: RunLatch,
        attempt: int | None,
        run_log: RunLog,
    ) -> None:
        super().__init__(adapter=adapter, unit=unit, latch=latch, attempt=attempt, run_log=run_log)
        self.progress = ProgressFacade(self)
        self._open_batch: _BatchContext | None = None

    @property
    def batch_open(self) -> bool:
        """True when a batch was entered and never exited."""
        return self._open_batch is not None

    def transaction(self) -> _BatchContext:
        """One batch transaction.  Commits on clean exit, rolls back on failure.

        Inside the block the atomic transaction-control rules apply: no DDL, no
        manual commit or rollback, and no hidden transaction boundaries.
        """
        self._latch.check()
        return _BatchContext(self)

    def _finish_batch(self, established: str | None, *, failed: bool) -> None:
        """Check the batch's transaction, then commit a clean batch or roll back a failed one.

        The check runs on both paths, because a hidden commit followed by an
        exception is still a contract violation and the exit code has to say
        so.  A violation, latched here or earlier in the batch, rolls back the
        remainder and replaces any exception the batch raised.  After an
        unknown outcome no SQL is issued at all, so the batch is abandoned
        without a rollback (spec Section 7.2).

        A batch that leaves with an exception is an ordinary failure: the
        author has the real error, the batch is rolled back, and nothing new is
        latched.  A clean exit from a batch whose transaction the database
        rolled back, or that cannot be committed, latches a failed batch,
        because the author never saw the transaction end.
        """
        latch = self._latch
        if not latch.latched:
            try:
                state = self._adapter.batch_transaction_state()
                if state is BatchTransactionState.ROLLED_BACK:
                    self._rollback_batch()
                    if failed:
                        return
                    raise batch_rolled_back(
                        latch, migration_id=self.migration_id, before="the batch ended"
                    )
                if state is BatchTransactionState.ENDED:
                    raise transaction_violation(
                        latch,
                        migration_id=self.migration_id,
                        detail="the batch transaction ended before the batch did",
                        outcome=BATCH_VIOLATION_OUTCOME,
                        phase="restartable_batch",
                    )
                check_transaction_identity(
                    self._adapter,
                    latch,
                    established,
                    migration_id=self.migration_id,
                    scope="batch",
                    outcome=BATCH_VIOLATION_OUTCOME,
                )
            except (ContractViolationError, UnknownOutcomeError):
                pass  # Latched by the check itself and raised below.
            except MigrationFailedError:
                raise
            except Exception as exc:
                # A definite rejection of the identity read.  On PostgreSQL it
                # fails this way inside a transaction an earlier statement
                # error aborted.  A failed batch reports its own exception as an
                # ordinary failure; a clean one could not be committed, which
                # latches a failed batch.
                self._rollback_batch()
                if failed:
                    return
                raise latch.latch_failure(
                    MigrationFailedError(
                        "batch transaction could not be checked before commit and was rolled "
                        f"back: {self._adapter.describe_exception(exc)}",
                        phase="restartable_batch",
                        migration_id=self.migration_id,
                    )
                ) from exc
        if latch.latched:
            if not latch.unknown:
                self._rollback_batch()
            if failed and latch.state is LatchState.BATCH_FAILED:
                return  # The batch's own exception propagates; the latch outranks it.
            latch.check()
        if failed:
            self._rollback_batch()
            return
        self._commit_batch()

    def _rollback_batch(self) -> None:
        try:
            self._adapter.rollback()
        except Exception:
            LOGGER.warning("rollback of the batch did not complete cleanly")

    def _commit_batch(self) -> None:
        try:
            self._adapter.durable_commit(Boundary.RESTARTABLE_BATCH, migration_id=self.migration_id)
        except UnknownOutcomeError:
            raise
        except Exception as exc:
            raise MigrationFailedError(
                f"batch commit was rejected by the server: {self._adapter.describe_exception(exc)}",
                phase="restartable_batch",
                migration_id=self.migration_id,
            ) from exc

    def ddl(self, sql: str) -> None:
        """Execute one admitted DDL statement outside any batch, with no open transaction."""
        self._latch.check()
        if self._in_batch:
            raise UsageError(
                "ctx.ddl() is not available inside a ctx.transaction() block",
                migration_id=self.migration_id,
            )
        statement = self._adapter.normalize_sql(sql)
        self._adapter.admit_ddl(statement)
        if self._adapter.has_open_transaction():
            raise UsageError(
                "ctx.ddl() requires no open transaction: the engine will not use a pre-DDL "
                "implicit commit to flush unrelated pending work",
                migration_id=self.migration_id,
            )
        hooks.fire(Boundary.RESTARTABLE_DDL, hooks.BEFORE_DDL)
        self._guard_call(
            "DDL execution",
            self._adapter.execute_ddl,
            statement,
            phase="restartable_ddl",
            commit_capable=True,
        )
        hooks.fire(Boundary.RESTARTABLE_DDL, hooks.AFTER_DDL)


def build_context(
    *, adapter: Adapter, unit: CapturedUnit, latch: RunLatch, attempt: int | None, run_log: RunLog
) -> _BaseContext:
    cls = RestartableContext if unit.mode is Mode.RESTARTABLE else AtomicContext
    return cls(adapter=adapter, unit=unit, latch=latch, attempt=attempt, run_log=run_log)
