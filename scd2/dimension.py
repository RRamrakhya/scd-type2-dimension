"""SCD Type 2 loader (SQLite here; the same SQL pattern is shipped for Snowflake and SQL Server in sql/).

Conventions
-----------
* Each version of a business key is one row with a half-open validity interval ``[valid_from, valid_to)``.
* The current version has ``valid_to = 9999-12-31`` and ``is_current = 1``.
* Changes are detected by comparing a hash of the *tracked* columns (``row_hash``), not column by column.
* A key that disappears from a full snapshot is closed (``valid_to = as_of``); if it comes back later it
  gets a new version, so history keeps a gap for the period it was absent.
* Dates are ISO strings; booleans are 0/1 (SQLite has neither type).
* Snapshots must be applied in date order; loading the same snapshot twice is a no-op.
"""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass

# Dates are stored as ISO-8601 text ('2026-01-31'), which sorts and compares correctly and is portable across engines.
HIGH_DATE = "9999-12-31"


@dataclass(frozen=True)
class Scd2Spec:
    """Which table, which business key, which columns trigger a new version (identifiers are trusted config)."""

    table: str = "dim_customer"
    key: str = "customer_id"
    tracked: tuple[str, ...] = ("name", "email", "city", "segment")

    @property
    def log_table(self) -> str:
        return f"{self.table}_load_log"



@dataclass
class LoadStats:
    as_of: str
    new: int = 0
    changed: int = 0
    deleted: int = 0
    unchanged: int = 0
    skipped: bool = False

    def __str__(self) -> str:
        if self.skipped:
            return f"{self.as_of}: already loaded, skipped"
        return (f"{self.as_of}: new={self.new} changed={self.changed} deleted={self.deleted} "
                f"unchanged={self.unchanged}")


def connect(path: str = ":memory:") -> sqlite3.Connection:
    """Autocommit connection (we manage transactions explicitly) with an md5() function registered for row hashing."""
    con = sqlite3.connect(path, isolation_level=None)
    con.create_function("md5", 1, lambda v: hashlib.md5(str(v).encode()).hexdigest(), deterministic=True)
    return con


def create_dimension(con: sqlite3.Connection, spec: Scd2Spec, column_types: dict[str, str]) -> None:
    cols = ",\n    ".join(f"{c} {column_types[c]}" for c in spec.tracked)
    con.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {spec.table} (
            sk         INTEGER PRIMARY KEY AUTOINCREMENT,   -- surrogate key, never reused
            {spec.key} {column_types[spec.key]} NOT NULL,
            {cols},
            row_hash   TEXT NOT NULL,
            valid_from TEXT NOT NULL,
            valid_to   TEXT NOT NULL,
            is_current INTEGER NOT NULL
        )"""
    )
    con.execute(f"CREATE TABLE IF NOT EXISTS {spec.log_table} (as_of TEXT PRIMARY KEY, loaded_at TEXT DEFAULT CURRENT_TIMESTAMP)")


def _hash_expr(spec: Scd2Spec, alias: str) -> str:
    parts = " || '|' || ".join(f"coalesce(CAST({alias}.{c} AS TEXT), '')" for c in spec.tracked)
    return f"md5({parts})"


def apply_snapshot(con: sqlite3.Connection, spec: Scd2Spec, staging: str, as_of: str) -> LoadStats:
    """Apply one full snapshot (a table/view named ``staging``) as of a date. Atomic and idempotent."""
    as_of = str(as_of)
    stats = LoadStats(as_of=as_of)
    k, t = spec.key, spec.table

    if con.execute(f"SELECT 1 FROM {spec.log_table} WHERE as_of = ?", (as_of,)).fetchone():
        stats.skipped = True
        return stats
    latest = con.execute(f"SELECT max(as_of) FROM {spec.log_table}").fetchone()[0]
    if latest is not None and as_of < latest:
        raise ValueError(f"snapshot {as_of} is older than the latest loaded snapshot {latest}; "
                         "SCD2 snapshots must be applied in date order (replay from the first affected date)")
    dupes = con.execute(f"SELECT count(*) - count(DISTINCT {k}) + count(*) FILTER (WHERE {k} IS NULL) FROM {staging}").fetchone()[0]
    if dupes:
        raise ValueError(f"staging table {staging} has duplicate or NULL business keys ({dupes} offending rows)")

    con.execute("BEGIN")
    try:
        con.execute("DROP TABLE IF EXISTS temp._stg")
        con.execute(f"CREATE TEMP TABLE _stg AS SELECT s.*, {_hash_expr(spec, 's')} AS row_hash FROM {staging} s")
        counts = con.execute(
            f"""
            SELECT
              count(*) FILTER (WHERE d.{k} IS NULL),
              count(*) FILTER (WHERE d.{k} IS NOT NULL AND d.row_hash <> s.row_hash),
              count(*) FILTER (WHERE d.{k} IS NOT NULL AND d.row_hash = s.row_hash)
            FROM _stg s LEFT JOIN {t} d ON d.{k} = s.{k} AND d.is_current = 1
            """
        ).fetchone()
        stats.new, stats.changed, stats.unchanged = counts
        stats.deleted = con.execute(
            f"SELECT count(*) FROM {t} d WHERE d.is_current = 1 AND NOT EXISTS (SELECT 1 FROM _stg s WHERE s.{k} = d.{k})"
        ).fetchone()[0]

        # 1. close versions that changed or whose key vanished from the snapshot
        con.execute(
            f"""
            UPDATE {t} SET valid_to = ?, is_current = 0
            WHERE is_current = 1 AND {k} IN (
                SELECT d.{k} FROM {t} d LEFT JOIN _stg s ON s.{k} = d.{k}
                WHERE d.is_current = 1 AND (s.{k} IS NULL OR s.row_hash <> d.row_hash))
            """,
            (as_of,),
        )
        # 2. insert a current version for every key that has none now (new keys + the ones just closed)
        cols = ", ".join(spec.tracked)
        s_cols = ", ".join(f"s.{c}" for c in spec.tracked)
        con.execute(
            f"""
            INSERT INTO {t} ({k}, {cols}, row_hash, valid_from, valid_to, is_current)
            SELECT s.{k}, {s_cols}, s.row_hash, ?, ?, 1
            FROM _stg s
            WHERE NOT EXISTS (SELECT 1 FROM {t} d WHERE d.{k} = s.{k} AND d.is_current = 1)
            """,
            (as_of, HIGH_DATE),
        )
        con.execute(f"INSERT INTO {spec.log_table} (as_of) VALUES (?)", (as_of,))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return stats


def check_integrity(con: sqlite3.Connection, spec: Scd2Spec) -> list[tuple[str, object]]:
    """Return (problem, key) pairs. An empty list means the dimension is structurally sound."""
    k, t = spec.key, spec.table
    return con.execute(
        f"""
        WITH ordered AS (
            SELECT {k}, valid_from, valid_to,
                   lead(valid_from) OVER (PARTITION BY {k} ORDER BY valid_from) AS next_from
            FROM {t})
        SELECT 'overlapping_versions', {k} FROM ordered WHERE next_from IS NOT NULL AND next_from < valid_to
        UNION ALL SELECT 'empty_interval', {k} FROM {t} WHERE valid_from >= valid_to
        UNION ALL SELECT 'multiple_current_versions', {k} FROM {t} WHERE is_current = 1 GROUP BY {k} HAVING count(*) > 1
        UNION ALL SELECT 'current_flag_mismatch', {k} FROM {t}
                  WHERE is_current <> (valid_to = '9999-12-31')
        UNION ALL SELECT 'duplicate_surrogate_key', CAST(sk AS TEXT) FROM {t} GROUP BY sk HAVING count(*) > 1
        """
    ).fetchall()


def as_of_view_sql(spec: Scd2Spec, date_expr: str) -> str:
    """SQL predicate for joining a fact to the dimension version that was valid on ``date_expr``."""
    return f"d.{spec.key} = f.{spec.key} AND {date_expr} >= d.valid_from AND {date_expr} < d.valid_to"
