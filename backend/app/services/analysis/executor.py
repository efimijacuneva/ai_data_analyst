"""Sandboxed DuckDB execution of compiler output.

Per execution: a fresh in-memory DuckDB connection with no file-system, network or
extension access, a memory cap, a thread cap and no disk spilling; the dataset is
exposed as one registered in-memory Arrow table (only the columns the plan needs);
configuration is locked; the statement is re-parsed by DuckDB and must be exactly
one SELECT; a watchdog interrupts it at the time limit; at most row_limit + 1 rows
are fetched. ``run_query`` (reading the columns, then executing: the steps that hold the
data) is what the service runs in a separate, killable process (DATA_ISOLATION).
"""

import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq

from app.services.analysis.compiler import DATASET_RELATION, CompiledQuery
from app.services.analysis.errors import (
    DatasetDataUnavailableError,
    QueryExecutionError,
    QueryResourceLimitError,
    QueryTimeoutError,
    ResultTooLargeError,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExecutionLimits:
    timeout_seconds: float
    memory_limit_mb: int
    threads: int


@dataclass(frozen=True)
class RawResult:
    table: Any  # pyarrow.Table, at most query.row_limit rows
    truncated: bool
    duration_ms: float


def sandbox_config(limits: ExecutionLimits) -> dict[str, Any]:
    return {
        # No file system or network: read_csv/read_parquet/COPY/ATTACH/INSTALL/http all fail.
        "enable_external_access": False,
        "autoinstall_known_extensions": False,
        "autoload_known_extensions": False,
        "allow_community_extensions": False,
        "allow_unsigned_extensions": False,
        "memory_limit": f"{limits.memory_limit_mb}MB",
        "threads": limits.threads,
        # No spilling to disk: exceeding the memory cap fails fast instead of thrashing.
        "temp_directory": "",
        "preserve_insertion_order": True,
    }


@dataclass(frozen=True)
class QueryTask:
    parquet_path: Path  # the version's Parquet copy, in the parent's temporary directory
    query: CompiledQuery
    limits: ExecutionLimits


def run_query(task: QueryTask) -> RawResult:
    table = load_table(task.parquet_path, task.query.source_columns)
    return execute(task.query, table, task.limits)


def load_table(parquet_path: Path, columns: tuple[str, ...]) -> Any:
    """Read only the columns the plan references from the version's Parquet copy."""
    try:
        table = pq.read_table(parquet_path, columns=list(columns))
    except (OSError, KeyError, ValueError) as exc:
        logger.error("parquet_read_failed", extra={"error_type": type(exc).__name__})
        raise DatasetDataUnavailableError() from exc
    return table


def execute(query: CompiledQuery, table: Any, limits: ExecutionLimits) -> RawResult:
    connection = duckdb.connect(":memory:", config=sandbox_config(limits))
    try:
        connection.register(DATASET_RELATION, table)
        connection.execute("SET lock_configuration = true")
        _require_single_select(connection, query.sql)

        watchdog = threading.Timer(limits.timeout_seconds, connection.interrupt)
        started = time.perf_counter()
        watchdog.start()
        try:
            result = connection.execute(query.sql, query.parameters).to_arrow_table()
        except duckdb.InterruptException as exc:
            raise QueryTimeoutError(
                f"The analysis took longer than {limits.timeout_seconds:g} seconds."
            ) from exc
        except duckdb.OutOfMemoryException as exc:
            raise QueryResourceLimitError() from exc
        except duckdb.Error as exc:
            # Type only: DuckDB messages can quote data values.
            logger.warning("query_execution_failed", extra={"error_type": type(exc).__name__})
            raise QueryExecutionError() from exc
        finally:
            watchdog.cancel()
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
    finally:
        connection.close()

    if result.num_rows > query.row_limit:
        if not query.explicit_limit:
            raise ResultTooLargeError(
                f"The result has more than {query.row_limit} rows. Aggregate the data, add "
                f"filters, or set an explicit 'limit' (top-N) of at most {query.row_limit}."
            )
        return RawResult(result.slice(0, query.row_limit), truncated=True, duration_ms=duration_ms)
    return RawResult(result, truncated=False, duration_ms=duration_ms)


def _require_single_select(connection: duckdb.DuckDBPyConnection, sql: str) -> None:
    """Defence in depth: the text must be one SELECT as written by the compiler.

    Both checks are needed: DuckDB's parser reports some rewritten statements (e.g.
    ``PRAGMA version``) as SELECT, and a prefix check alone would miss "SELECT 1; ...".
    """
    statements = connection.extract_statements(sql)
    if (
        len(statements) != 1
        or statements[0].type != duckdb.StatementType.SELECT
        or not sql.startswith(("SELECT ", "WITH "))
    ):
        raise RuntimeError("Refusing to execute anything other than a single SELECT")
