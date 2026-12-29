"""SQLite persistence layer for clan reports (snapshots), comparisons, overrides, and rank rules."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
import secrets
import sqlite3
import threading

from src.scraper import Member

VALID_PERIOD_TYPES: tuple[str, ...] = ("start", "end", "manual", "report")
_UNSET = object()
_REPORT_CODE_RE = re.compile(r"^(?:rpt-?)?(\d+)$", re.IGNORECASE)


@dataclass(frozen=True)
class SnapshotRecord:
    """Metadata describing a persisted clan roster snapshot / report."""

    id: int
    period_type: str
    created_at: str
    note: str
    member_count: int
    report_code: str = ""
    web_token: str = ""
    created_by_id: int | None = None
    created_by_name: str = ""


@dataclass(frozen=True)
class ComparisonRecord:
    """Metadata describing a persisted comparison between two clan reports."""

    id: int
    comparison_code: str
    web_token: str
    start_snapshot_id: int
    end_snapshot_id: int
    created_at: str
    created_by_id: int | None
    created_by_name: str
    note: str = ""


@dataclass(frozen=True)
class MemberOverride:
    """Manual Discord mapping and report-exclusion flags for an IGN."""

    ign: str
    discord_id: int | None
    ignored_in_reports: bool
    updated_at: str


@dataclass(frozen=True)
class RankRule:
    """Minimum requirements to be promoted to `target_rank`."""

    target_rank: int
    min_days: int
    min_deposited: int


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_type TEXT NOT NULL CHECK (period_type IN ('start', 'end', 'manual', 'report')),
    created_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    report_code TEXT UNIQUE,
    web_token TEXT UNIQUE,
    created_by_id INTEGER,
    created_by_name TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS snapshot_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    ign TEXT NOT NULL,
    rank INTEGER NOT NULL,
    days INTEGER NOT NULL,
    total_deposited INTEGER NOT NULL,
    UNIQUE(snapshot_id, ign)
);

CREATE INDEX IF NOT EXISTS idx_snapshot_members_snapshot_id
    ON snapshot_members(snapshot_id);

CREATE INDEX IF NOT EXISTS idx_snapshots_period_created
    ON snapshots(period_type, created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS report_comparisons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    comparison_code TEXT UNIQUE,
    web_token TEXT NOT NULL UNIQUE,
    start_snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    end_snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    created_by_id INTEGER,
    created_by_name TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_report_comparisons_created
    ON report_comparisons(created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS member_overrides (
    ign_key TEXT PRIMARY KEY,
    ign TEXT NOT NULL,
    discord_id INTEGER,
    ignored_in_reports INTEGER NOT NULL DEFAULT 0 CHECK (ignored_in_reports IN (0, 1)),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rank_rules (
    target_rank INTEGER PRIMARY KEY CHECK (target_rank >= 2),
    min_days INTEGER NOT NULL CHECK (min_days >= 0),
    min_deposited INTEGER NOT NULL CHECK (min_deposited >= 0)
);
"""


def _utc_now_iso(dt: datetime | None = None) -> str:
    value = dt if dt is not None else datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def _ign_key(ign: str) -> str:
    cleaned = ign.strip()
    if not cleaned:
        raise ValueError("IGN cannot be empty")
    return cleaned.casefold()


def format_report_code(snapshot_id: int) -> str:
    """Format a human-readable report code such as ``RPT-0001``."""
    return f"RPT-{snapshot_id:04d}"


def format_comparison_code(comparison_id: int) -> str:
    """Format a human-readable comparison code such as ``CMP-0001``."""
    return f"CMP-{comparison_id:04d}"


def _new_web_token() -> str:
    return secrets.token_urlsafe(12)


class ClanDatabase:
    """SQLite database wrapper for Requiem clan reports and tracking."""

    def __init__(self, db_path: str | Path = "data/clan.db") -> None:
        self._raw_path = str(db_path)
        self._is_memory = self._raw_path == ":memory:"
        self._lock = threading.RLock()
        self._memory_conn: sqlite3.Connection | None = None

        if not self._is_memory:
            path = Path(self._raw_path)
            if path.parent and str(path.parent) not in ("", "."):
                path.parent.mkdir(parents=True, exist_ok=True)

        self.initialize()

    @property
    def db_path(self) -> str:
        """Return the configured database path."""
        return self._raw_path

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._raw_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._is_memory:
                if self._memory_conn is None:
                    self._memory_conn = self._open_connection()
                conn = self._memory_conn
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            else:
                conn = self._open_connection()
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()

    def close(self) -> None:
        """Close any persistent in-memory connection."""
        with self._lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None

    def __enter__(self) -> ClanDatabase:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def initialize(self) -> None:
        """Create tables/indexes and migrate legacy databases safely."""
        with self._connection() as conn:
            conn.executescript(_SCHEMA_SQL)
            self._migrate_snapshots_table(conn)

    @staticmethod
    def _migrate_snapshots_table(conn: sqlite3.Connection) -> None:
        """Backfill new report metadata columns on existing databases."""
        existing_cols = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(snapshots)").fetchall()
        }

        if "report_code" not in existing_cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN report_code TEXT")
        if "web_token" not in existing_cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN web_token TEXT")
        if "created_by_id" not in existing_cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN created_by_id INTEGER")
        if "created_by_name" not in existing_cols:
            conn.execute(
                "ALTER TABLE snapshots ADD COLUMN created_by_name TEXT NOT NULL DEFAULT ''"
            )

        # Ensure unique indexes exist for legacy migrated tables
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_snapshots_report_code ON snapshots(report_code)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_snapshots_web_token ON snapshots(web_token)"
        )

        # Backfill report_code and web_token for any existing rows created before v2
        rows = conn.execute(
            "SELECT id, report_code, web_token FROM snapshots WHERE report_code IS NULL OR web_token IS NULL"
        ).fetchall()
        for row in rows:
            snap_id = int(row["id"])
            code = row["report_code"] or format_report_code(snap_id)
            token = row["web_token"] or _new_web_token()
            conn.execute(
                "UPDATE snapshots SET report_code = ?, web_token = ? WHERE id = ?",
                (code, token, snap_id),
            )

    # ------------------------------------------------------------------
    # Snapshots / Reports
    # ------------------------------------------------------------------

    def create_snapshot(
        self,
        period_type: str,
        members: Sequence[Member],
        *,
        created_at: datetime | None = None,
        note: str = "",
        created_by_id: int | None = None,
        created_by_name: str = "",
    ) -> SnapshotRecord:
        """Persist a new clan roster snapshot/report and its member rows."""
        normalized_type = period_type.strip().lower()
        if normalized_type not in VALID_PERIOD_TYPES:
            raise ValueError(
                f"Invalid period_type {period_type!r}; expected one of {VALID_PERIOD_TYPES}"
            )

        timestamp = _utc_now_iso(created_at)
        web_token = _new_web_token()
        clean_creator = created_by_name.strip()

        # Deduplicate by case-insensitive IGN if duplicate rows exist (last wins).
        unique_members: dict[str, Member] = {}
        for member in members:
            unique_members[_ign_key(member.ign)] = member
        member_rows = list(unique_members.values())

        with self._connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO snapshots (
                    period_type, created_at, note, web_token, created_by_id, created_by_name
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized_type,
                    timestamp,
                    note,
                    web_token,
                    created_by_id,
                    clean_creator,
                ),
            )
            snapshot_id = int(cursor.lastrowid)
            report_code = format_report_code(snapshot_id)

            conn.execute(
                "UPDATE snapshots SET report_code = ? WHERE id = ?",
                (report_code, snapshot_id),
            )

            conn.executemany(
                """
                INSERT INTO snapshot_members (
                    snapshot_id, ign, rank, days, total_deposited
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        snapshot_id,
                        member.ign,
                        member.rank,
                        member.days,
                        member.total_deposited,
                    )
                    for member in member_rows
                ],
            )

        return SnapshotRecord(
            id=snapshot_id,
            period_type=normalized_type,
            created_at=timestamp,
            note=note,
            member_count=len(member_rows),
            report_code=report_code,
            web_token=web_token,
            created_by_id=created_by_id,
            created_by_name=clean_creator,
        )

    def get_snapshot(self, snapshot_id: int) -> SnapshotRecord | None:
        """Fetch metadata for a single snapshot by numeric ID."""
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT
                    s.id,
                    s.period_type,
                    s.created_at,
                    s.note,
                    s.report_code,
                    s.web_token,
                    s.created_by_id,
                    s.created_by_name,
                    COUNT(sm.id) AS member_count
                FROM snapshots s
                LEFT JOIN snapshot_members sm ON sm.snapshot_id = s.id
                WHERE s.id = ?
                GROUP BY s.id
                """,
                (snapshot_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_snapshot(row)

    def get_snapshot_by_token(self, web_token: str) -> SnapshotRecord | None:
        """Fetch a snapshot by its URL web token."""
        token = web_token.strip()
        if not token:
            return None
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT
                    s.id,
                    s.period_type,
                    s.created_at,
                    s.note,
                    s.report_code,
                    s.web_token,
                    s.created_by_id,
                    s.created_by_name,
                    COUNT(sm.id) AS member_count
                FROM snapshots s
                LEFT JOIN snapshot_members sm ON sm.snapshot_id = s.id
                WHERE s.web_token = ?
                GROUP BY s.id
                """,
                (token,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_snapshot(row)

    def resolve_snapshot(self, identifier: str | int) -> SnapshotRecord | None:
        """Resolve a snapshot from a report code (``RPT-0001``), ``#1``, or numeric ID."""
        if isinstance(identifier, int):
            return self.get_snapshot(identifier)

        raw = identifier.strip().lstrip("#")
        if not raw:
            return None

        # Try exact report_code match (case-insensitive)
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT
                    s.id,
                    s.period_type,
                    s.created_at,
                    s.note,
                    s.report_code,
                    s.web_token,
                    s.created_by_id,
                    s.created_by_name,
                    COUNT(sm.id) AS member_count
                FROM snapshots s
                LEFT JOIN snapshot_members sm ON sm.snapshot_id = s.id
                WHERE LOWER(s.report_code) = LOWER(?)
                GROUP BY s.id
                """,
                (raw,),
            ).fetchone()
        if row is not None:
            return self._row_to_snapshot(row)

        match = _REPORT_CODE_RE.match(raw)
        if match:
            return self.get_snapshot(int(match.group(1)))
        return None

    def get_snapshot_members(self, snapshot_id: int) -> list[Member]:
        """Return all member rows stored for a snapshot."""
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT ign, rank, days, total_deposited
                FROM snapshot_members
                WHERE snapshot_id = ?
                ORDER BY id ASC
                """,
                (snapshot_id,),
            ).fetchall()
        return [
            Member(
                ign=str(row["ign"]),
                rank=int(row["rank"]),
                days=int(row["days"]),
                total_deposited=int(row["total_deposited"]),
            )
            for row in rows
        ]

    def get_latest_snapshot(
        self,
        period_type: str | None = None,
    ) -> SnapshotRecord | None:
        """Return the most recent snapshot, optionally filtered by `period_type`."""
        snapshots = self.list_snapshots(limit=1, period_type=period_type)
        return snapshots[0] if snapshots else None

    def list_snapshots(
        self,
        *,
        limit: int = 20,
        period_type: str | None = None,
    ) -> list[SnapshotRecord]:
        """List recent snapshots ordered newest first."""
        if limit <= 0:
            return []

        params: list[object] = []
        where_clause = ""
        if period_type is not None:
            normalized_type = period_type.strip().lower()
            if normalized_type not in VALID_PERIOD_TYPES:
                raise ValueError(
                    f"Invalid period_type {period_type!r}; expected one of {VALID_PERIOD_TYPES}"
                )
            where_clause = "WHERE s.period_type = ?"
            params.append(normalized_type)

        params.append(limit)
        with self._connection() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    s.id,
                    s.period_type,
                    s.created_at,
                    s.note,
                    s.report_code,
                    s.web_token,
                    s.created_by_id,
                    s.created_by_name,
                    COUNT(sm.id) AS member_count
                FROM snapshots s
                LEFT JOIN snapshot_members sm ON sm.snapshot_id = s.id
                {where_clause}
                GROUP BY s.id
                ORDER BY s.created_at DESC, s.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._row_to_snapshot(row) for row in rows]

    def delete_snapshot(self, snapshot_id: int) -> bool:
        """Delete a snapshot and its associated member rows."""
        with self._connection() as conn:
            cursor = conn.execute(
                "DELETE FROM snapshots WHERE id = ?",
                (snapshot_id,),
            )
            return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Report Comparisons
    # ------------------------------------------------------------------

    def create_comparison(
        self,
        start_snapshot_id: int,
        end_snapshot_id: int,
        *,
        created_at: datetime | None = None,
        created_by_id: int | None = None,
        created_by_name: str = "",
        note: str = "",
    ) -> ComparisonRecord:
        """Persist a comparison between two snapshots for hosted HTML links."""
        timestamp = _utc_now_iso(created_at)
        web_token = _new_web_token()
        clean_creator = created_by_name.strip()

        with self._connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO report_comparisons (
                    web_token,
                    start_snapshot_id,
                    end_snapshot_id,
                    created_at,
                    created_by_id,
                    created_by_name,
                    note
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    web_token,
                    start_snapshot_id,
                    end_snapshot_id,
                    timestamp,
                    created_by_id,
                    clean_creator,
                    note,
                ),
            )
            comp_id = int(cursor.lastrowid)
            comp_code = format_comparison_code(comp_id)
            conn.execute(
                "UPDATE report_comparisons SET comparison_code = ? WHERE id = ?",
                (comp_code, comp_id),
            )

        return ComparisonRecord(
            id=comp_id,
            comparison_code=comp_code,
            web_token=web_token,
            start_snapshot_id=start_snapshot_id,
            end_snapshot_id=end_snapshot_id,
            created_at=timestamp,
            created_by_id=created_by_id,
            created_by_name=clean_creator,
            note=note,
        )

    def get_comparison_by_token(self, web_token: str) -> ComparisonRecord | None:
        """Fetch a persisted comparison by its URL web token."""
        token = web_token.strip()
        if not token:
            return None
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT
                    id,
                    comparison_code,
                    web_token,
                    start_snapshot_id,
                    end_snapshot_id,
                    created_at,
                    created_by_id,
                    created_by_name,
                    note
                FROM report_comparisons
                WHERE web_token = ?
                """,
                (token,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_comparison(row)

    def list_comparisons(self, *, limit: int = 20) -> list[ComparisonRecord]:
        """List recent report comparisons ordered newest first."""
        if limit <= 0:
            return []
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    id,
                    comparison_code,
                    web_token,
                    start_snapshot_id,
                    end_snapshot_id,
                    created_at,
                    created_by_id,
                    created_by_name,
                    note
                FROM report_comparisons
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._row_to_comparison(row) for row in rows]

    # ------------------------------------------------------------------
    # Member Overrides
    # ------------------------------------------------------------------

    def upsert_member_override(
        self,
        ign: str,
        *,
        discord_id: int | None | object = _UNSET,
        ignored_in_reports: bool | object = _UNSET,
        updated_at: datetime | None = None,
    ) -> MemberOverride:
        """Create or update an IGN override record.

        Fields omitted (left as default) preserve any existing stored value
        when updating an existing override.
        """
        cleaned_ign = ign.strip()
        key = _ign_key(cleaned_ign)
        timestamp = _utc_now_iso(updated_at)

        with self._connection() as conn:
            existing = conn.execute(
                """
                SELECT ign, discord_id, ignored_in_reports
                FROM member_overrides
                WHERE ign_key = ?
                """,
                (key,),
            ).fetchone()

            if existing is not None:
                final_discord_id = (
                    existing["discord_id"] if discord_id is _UNSET else discord_id
                )
                final_ignored = (
                    bool(existing["ignored_in_reports"])
                    if ignored_in_reports is _UNSET
                    else bool(ignored_in_reports)
                )
            else:
                final_discord_id = None if discord_id is _UNSET else discord_id
                final_ignored = (
                    False if ignored_in_reports is _UNSET else bool(ignored_in_reports)
                )

            if final_discord_id is not None and not isinstance(final_discord_id, int):
                raise TypeError("discord_id must be an integer or None")

            conn.execute(
                """
                INSERT INTO member_overrides (
                    ign_key, ign, discord_id, ignored_in_reports, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(ign_key) DO UPDATE SET
                    ign = excluded.ign,
                    discord_id = excluded.discord_id,
                    ignored_in_reports = excluded.ignored_in_reports,
                    updated_at = excluded.updated_at
                """,
                (
                    key,
                    cleaned_ign,
                    final_discord_id,
                    1 if final_ignored else 0,
                    timestamp,
                ),
            )

        return MemberOverride(
            ign=cleaned_ign,
            discord_id=final_discord_id,
            ignored_in_reports=final_ignored,
            updated_at=timestamp,
        )

    def get_member_override(self, ign: str) -> MemberOverride | None:
        """Retrieve a member override by IGN (case-insensitive)."""
        key = _ign_key(ign)
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT ign, discord_id, ignored_in_reports, updated_at
                FROM member_overrides
                WHERE ign_key = ?
                """,
                (key,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_override(row)

    def list_member_overrides(self) -> list[MemberOverride]:
        """List all stored member overrides ordered by IGN."""
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT ign, discord_id, ignored_in_reports, updated_at
                FROM member_overrides
                ORDER BY ign_key ASC
                """
            ).fetchall()
        return [self._row_to_override(row) for row in rows]

    def delete_member_override(self, ign: str) -> bool:
        """Delete a member override by IGN (case-insensitive)."""
        key = _ign_key(ign)
        with self._connection() as conn:
            cursor = conn.execute(
                "DELETE FROM member_overrides WHERE ign_key = ?",
                (key,),
            )
            return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Rank Rules
    # ------------------------------------------------------------------

    def set_rank_rule(
        self,
        target_rank: int,
        min_days: int,
        min_deposited: int,
    ) -> RankRule:
        """Create or update promotion requirements for `target_rank`."""
        if target_rank < 2:
            raise ValueError("target_rank must be at least 2")
        if min_days < 0:
            raise ValueError("min_days must be non-negative")
        if min_deposited < 0:
            raise ValueError("min_deposited must be non-negative")

        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO rank_rules (target_rank, min_days, min_deposited)
                VALUES (?, ?, ?)
                ON CONFLICT(target_rank) DO UPDATE SET
                    min_days = excluded.min_days,
                    min_deposited = excluded.min_deposited
                """,
                (target_rank, min_days, min_deposited),
            )
        return RankRule(
            target_rank=target_rank,
            min_days=min_days,
            min_deposited=min_deposited,
        )

    def get_rank_rule(self, target_rank: int) -> RankRule | None:
        """Retrieve a single rank rule by `target_rank`."""
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT target_rank, min_days, min_deposited
                FROM rank_rules
                WHERE target_rank = ?
                """,
                (target_rank,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_rank_rule(row)

    def list_rank_rules(self) -> list[RankRule]:
        """List all rank rules ordered by ascending `target_rank`."""
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT target_rank, min_days, min_deposited
                FROM rank_rules
                ORDER BY target_rank ASC
                """
            ).fetchall()
        return [self._row_to_rank_rule(row) for row in rows]

    def delete_rank_rule(self, target_rank: int) -> bool:
        """Delete a rank rule by `target_rank`."""
        with self._connection() as conn:
            cursor = conn.execute(
                "DELETE FROM rank_rules WHERE target_rank = ?",
                (target_rank,),
            )
            return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Row mappers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> SnapshotRecord:
        snap_id = int(row["id"])
        return SnapshotRecord(
            id=snap_id,
            period_type=str(row["period_type"]),
            created_at=str(row["created_at"]),
            note=str(row["note"]),
            member_count=int(row["member_count"]),
            report_code=str(row["report_code"] or format_report_code(snap_id)),
            web_token=str(row["web_token"] or ""),
            created_by_id=(
                int(row["created_by_id"]) if row["created_by_id"] is not None else None
            ),
            created_by_name=str(row["created_by_name"] or ""),
        )

    @staticmethod
    def _row_to_comparison(row: sqlite3.Row) -> ComparisonRecord:
        comp_id = int(row["id"])
        return ComparisonRecord(
            id=comp_id,
            comparison_code=str(
                row["comparison_code"] or format_comparison_code(comp_id)
            ),
            web_token=str(row["web_token"]),
            start_snapshot_id=int(row["start_snapshot_id"]),
            end_snapshot_id=int(row["end_snapshot_id"]),
            created_at=str(row["created_at"]),
            created_by_id=(
                int(row["created_by_id"]) if row["created_by_id"] is not None else None
            ),
            created_by_name=str(row["created_by_name"] or ""),
            note=str(row["note"] or ""),
        )

    @staticmethod
    def _row_to_override(row: sqlite3.Row) -> MemberOverride:
        return MemberOverride(
            ign=str(row["ign"]),
            discord_id=int(row["discord_id"]) if row["discord_id"] is not None else None,
            ignored_in_reports=bool(row["ignored_in_reports"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_rank_rule(row: sqlite3.Row) -> RankRule:
        return RankRule(
            target_rank=int(row["target_rank"]),
            min_days=int(row["min_days"]),
            min_deposited=int(row["min_deposited"]),
        )
