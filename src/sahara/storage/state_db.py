"""SQLite state database for Sahara."""

from __future__ import annotations

import datetime
import json
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock

from sahara.models import FileRecord, StorageTier

__all__ = ["StateDB", "DB_PATH"]

DB_PATH = Path.home() / ".sahara" / "state.db"

EGRESS_OUTCOMES = ("previewed", "sent", "declined", "failed")
EGRESS_QUERY_LIMIT = 500

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS files (
    s3_prefix           TEXT    NOT NULL DEFAULT '',
    relative_path       TEXT    NOT NULL,
    sha256_checksum     TEXT    NOT NULL,
    size_bytes          INTEGER NOT NULL DEFAULT 0,
    tier                TEXT    NOT NULL DEFAULT 'STANDARD',
    s3_etag             TEXT    NOT NULL DEFAULT '',
    last_sync_at        TEXT    NOT NULL,
    local_modified_at   TEXT    NOT NULL,
    remote_modified_at  TEXT    NOT NULL,
    archived_at         TEXT,
    restore_job_id      TEXT,
    restore_expires_at  TEXT,
    is_deleted          INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (s3_prefix, relative_path)
);

CREATE INDEX IF NOT EXISTS idx_files_tier       ON files (s3_prefix, tier);
CREATE INDEX IF NOT EXISTS idx_files_is_deleted ON files (s3_prefix, is_deleted);
CREATE INDEX IF NOT EXISTS idx_files_sha256     ON files (sha256_checksum);

CREATE TABLE IF NOT EXISTS history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    s3_prefix       TEXT    NOT NULL DEFAULT '',
    relative_path   TEXT    NOT NULL,
    operation       TEXT    NOT NULL,
    sha256          TEXT,
    size_bytes      INTEGER,
    tier            TEXT,
    occurred_at     TEXT    NOT NULL,
    details         TEXT
);

CREATE INDEX IF NOT EXISTS idx_history_path       ON history (s3_prefix, relative_path);
CREATE INDEX IF NOT EXISTS idx_history_occurred   ON history (occurred_at);

CREATE TABLE IF NOT EXISTS pending_multipart (
    s3_prefix       TEXT    NOT NULL DEFAULT '',
    relative_path   TEXT    NOT NULL,
    s3_key          TEXT    NOT NULL,
    upload_id       TEXT    NOT NULL,
    file_sha256     TEXT    NOT NULL,
    size_bytes      INTEGER NOT NULL DEFAULT 0,
    parts_json      TEXT    NOT NULL DEFAULT '[]',
    started_at      TEXT    NOT NULL,
    PRIMARY KEY (s3_prefix, relative_path)
);

CREATE TABLE IF NOT EXISTS sync_targets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    local_path  TEXT    NOT NULL UNIQUE,
    s3_prefix   TEXT    NOT NULL UNIQUE,
    added_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS content_roots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    local_path      TEXT    NOT NULL UNIQUE,
    storage_prefix  TEXT    NOT NULL UNIQUE,
    is_primary      INTEGER NOT NULL DEFAULT 0,
    sync_enabled    INTEGER NOT NULL DEFAULT 0,
    added_at        TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS index_entries (
    storage_prefix  TEXT    NOT NULL DEFAULT '',
    relative_path   TEXT    NOT NULL,
    content_hash    TEXT,
    size_bytes      INTEGER NOT NULL DEFAULT 0,
    modified_ns     INTEGER NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL,
    reason          TEXT,
    last_seen_at    TEXT    NOT NULL,
    indexed_at      TEXT,
    PRIMARY KEY (storage_prefix, relative_path)
);

CREATE INDEX IF NOT EXISTS idx_index_entries_status
    ON index_entries (storage_prefix, status);

CREATE TABLE IF NOT EXISTS storage_residency (
    storage_prefix  TEXT NOT NULL DEFAULT '',
    relative_path   TEXT NOT NULL,
    local_state     TEXT NOT NULL,
    remote_state    TEXT NOT NULL,
    offloaded_at    TEXT,
    fetched_at      TEXT,
    PRIMARY KEY (storage_prefix, relative_path)
);

CREATE TABLE IF NOT EXISTS config_kv (
    key     TEXT    PRIMARY KEY,
    value   TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS embeddings (
    s3_prefix       TEXT    NOT NULL DEFAULT '',
    relative_path   TEXT    NOT NULL,
    content_hash    TEXT    NOT NULL,
    embedding_json  TEXT    NOT NULL,
    snippet         TEXT    NOT NULL DEFAULT '',
    indexed_at      TEXT    NOT NULL,
    PRIMARY KEY (s3_prefix, relative_path)
);

CREATE INDEX IF NOT EXISTS idx_embeddings_prefix ON embeddings (s3_prefix);

CREATE TABLE IF NOT EXISTS chunks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    storage_prefix  TEXT    NOT NULL DEFAULT '',
    relative_path   TEXT    NOT NULL,
    chunk_index     INTEGER NOT NULL,
    content_hash    TEXT    NOT NULL,
    chunk_text      TEXT    NOT NULL,
    indexed_at      TEXT    NOT NULL,
    UNIQUE(storage_prefix, relative_path, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_chunks_prefix ON chunks (storage_prefix);
CREATE INDEX IF NOT EXISTS idx_chunks_path   ON chunks (storage_prefix, relative_path);

CREATE TABLE IF NOT EXISTS memory_items (
    memory_id       TEXT    PRIMARY KEY,
    storage_prefix  TEXT    NOT NULL,
    relative_path   TEXT    NOT NULL,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    title           TEXT    NOT NULL,
    source_type     TEXT    NOT NULL,
    source_url      TEXT    NOT NULL DEFAULT '',
    source_id       TEXT    NOT NULL DEFAULT '',
    canonical_url   TEXT    NOT NULL DEFAULT '',
    tags_json       TEXT    NOT NULL DEFAULT '[]',
    content_hash    TEXT    NOT NULL,
    idempotency_key TEXT    NOT NULL DEFAULT '',
    UNIQUE(storage_prefix, relative_path)
);

CREATE INDEX IF NOT EXISTS idx_memory_items_updated
    ON memory_items (updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_memory_items_source
    ON memory_items (source_type, source_id);
CREATE INDEX IF NOT EXISTS idx_memory_items_url
    ON memory_items (canonical_url);
CREATE INDEX IF NOT EXISTS idx_memory_items_hash
    ON memory_items (content_hash);
CREATE INDEX IF NOT EXISTS idx_memory_items_idempotency
    ON memory_items (idempotency_key);

CREATE TABLE IF NOT EXISTS memory_delete_journal (
    token                TEXT PRIMARY KEY,
    memory_id            TEXT NOT NULL,
    storage_prefix       TEXT NOT NULL,
    relative_path        TEXT NOT NULL,
    staged_relative_path TEXT NOT NULL,
    state                TEXT NOT NULL CHECK(state IN ('prepared', 'committed')),
    created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_memory_audit (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    requested_at         TEXT    NOT NULL,
    completed_at         TEXT,
    outcome              TEXT    NOT NULL,
    memory_id            TEXT,
    source_type          TEXT    NOT NULL,
    idempotency_key_hash TEXT    NOT NULL,
    details              TEXT
);

CREATE INDEX IF NOT EXISTS idx_mcp_memory_audit_requested
    ON mcp_memory_audit (requested_at DESC);

CREATE TABLE IF NOT EXISTS egress_audit (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    requested_at  TEXT    NOT NULL,
    provider      TEXT    NOT NULL,
    model         TEXT,
    destination   TEXT,
    query         TEXT    NOT NULL,
    sources_json  TEXT    NOT NULL,
    char_count    INTEGER NOT NULL,
    est_tokens    INTEGER NOT NULL,
    outcome       TEXT    NOT NULL
                  CHECK(outcome IN ('previewed', 'sent', 'declined', 'failed')),
    details       TEXT
);

CREATE INDEX IF NOT EXISTS idx_egress_audit_requested
    ON egress_audit (requested_at DESC);

CREATE TABLE IF NOT EXISTS mobile_devices (
    device_id       TEXT    PRIMARY KEY,
    name            TEXT    NOT NULL UNIQUE,
    token_hash      TEXT    NOT NULL UNIQUE,
    scopes_json     TEXT    NOT NULL,
    created_at      TEXT    NOT NULL,
    revoked_at      TEXT,
    last_used_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_mobile_devices_token
    ON mobile_devices (token_hash);

CREATE TABLE IF NOT EXISTS mobile_memory_audit (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    requested_at         TEXT    NOT NULL,
    completed_at         TEXT,
    outcome              TEXT    NOT NULL,
    device_id            TEXT,
    device_name          TEXT,
    scope                TEXT    NOT NULL,
    source_type          TEXT    NOT NULL,
    idempotency_key_hash TEXT    NOT NULL,
    memory_id            TEXT,
    client_addr          TEXT    NOT NULL DEFAULT '',
    details              TEXT
);

CREATE INDEX IF NOT EXISTS idx_mobile_memory_audit_requested
    ON mobile_memory_audit (requested_at DESC);
"""


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    """Apply required SQLite PRAGMAs to every new connection."""
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")


def _row_to_file_record(row: sqlite3.Row) -> FileRecord:
    def _dt(val: str | None) -> datetime.datetime | None:
        if val is None:
            return None
        return datetime.datetime.fromisoformat(val)

    return FileRecord(
        relative_path=row["relative_path"],
        sha256_checksum=row["sha256_checksum"],
        size_bytes=row["size_bytes"],
        tier=row["tier"],
        s3_etag=row["s3_etag"],
        last_sync_at=datetime.datetime.fromisoformat(row["last_sync_at"]),
        local_modified_at=datetime.datetime.fromisoformat(row["local_modified_at"]),
        remote_modified_at=datetime.datetime.fromisoformat(row["remote_modified_at"]),
        archived_at=_dt(row["archived_at"]),
        restore_job_id=row["restore_job_id"],
        restore_expires_at=_dt(row["restore_expires_at"]),
        is_deleted=bool(row["is_deleted"]),
    )


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """Add s3_prefix namespacing (idempotent — runs once on old databases)."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
    if not cols:
        return  # empty DB — SCHEMA_SQL will create fresh tables with s3_prefix
    if "s3_prefix" in cols:
        return  # already migrated

    # files: rename → recreate with composite PK → copy → drop
    conn.executescript("""
        ALTER TABLE files RENAME TO files_old;

        CREATE TABLE files (
            s3_prefix           TEXT    NOT NULL DEFAULT '',
            relative_path       TEXT    NOT NULL,
            sha256_checksum     TEXT    NOT NULL,
            size_bytes          INTEGER NOT NULL DEFAULT 0,
            tier                TEXT    NOT NULL DEFAULT 'STANDARD',
            s3_etag             TEXT    NOT NULL DEFAULT '',
            last_sync_at        TEXT    NOT NULL,
            local_modified_at   TEXT    NOT NULL,
            remote_modified_at  TEXT    NOT NULL,
            archived_at         TEXT,
            restore_job_id      TEXT,
            restore_expires_at  TEXT,
            is_deleted          INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (s3_prefix, relative_path)
        );

        INSERT INTO files
            (s3_prefix, relative_path, sha256_checksum, size_bytes, tier, s3_etag,
             last_sync_at, local_modified_at, remote_modified_at, archived_at,
             restore_job_id, restore_expires_at, is_deleted)
        SELECT
            '', relative_path, sha256_checksum, size_bytes, tier, s3_etag,
            last_sync_at, local_modified_at, remote_modified_at, archived_at,
            restore_job_id, restore_expires_at, is_deleted
        FROM files_old;

        DROP TABLE files_old;

        CREATE INDEX IF NOT EXISTS idx_files_tier
            ON files (s3_prefix, tier);
        CREATE INDEX IF NOT EXISTS idx_files_is_deleted
            ON files (s3_prefix, is_deleted);
        CREATE INDEX IF NOT EXISTS idx_files_sha256
            ON files (sha256_checksum);
    """)

    # history: ADD COLUMN is sufficient (no PK change needed)
    conn.execute(
        "ALTER TABLE history ADD COLUMN s3_prefix TEXT NOT NULL DEFAULT ''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_history_path "
        "ON history (s3_prefix, relative_path)"
    )

    # pending_multipart: rename → recreate → copy → drop
    conn.executescript("""
        ALTER TABLE pending_multipart RENAME TO pending_multipart_old;

        CREATE TABLE pending_multipart (
            s3_prefix       TEXT    NOT NULL DEFAULT '',
            relative_path   TEXT    NOT NULL,
            s3_key          TEXT    NOT NULL,
            upload_id       TEXT    NOT NULL,
            file_sha256     TEXT    NOT NULL,
            size_bytes      INTEGER NOT NULL DEFAULT 0,
            parts_json      TEXT    NOT NULL DEFAULT '[]',
            started_at      TEXT    NOT NULL,
            PRIMARY KEY (s3_prefix, relative_path)
        );

        INSERT INTO pending_multipart
            (s3_prefix, relative_path, s3_key, upload_id, file_sha256,
             size_bytes, parts_json, started_at)
        SELECT
            '', relative_path, s3_key, upload_id, file_sha256,
            size_bytes, parts_json, started_at
        FROM pending_multipart_old;

        DROP TABLE pending_multipart_old;
    """)

    # sync_targets table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sync_targets (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            local_path  TEXT    NOT NULL UNIQUE,
            s3_prefix   TEXT    NOT NULL UNIQUE,
            added_at    TEXT    NOT NULL
        )
    """)

    conn.commit()


def _try_load_sqlite_vec(conn: sqlite3.Connection) -> bool:
    """Load the sqlite-vec extension if available. Returns True on success."""
    try:
        import sqlite_vec  # type: ignore[import]
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        return True
    except Exception:
        return False


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """Create vec_chunks virtual table for ANN search (idempotent)."""
    # Check if chunks table exists (created by _SCHEMA_SQL in v3+)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    if "chunks" not in tables:
        return  # schema not yet applied (shouldn't happen)

    # vec_chunks is a virtual table — check via sqlite_master
    virtual_tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' OR type='shadow'"
    ).fetchall()}
    if "vec_chunks" in virtual_tables:
        return  # already exists

    has_vec = _try_load_sqlite_vec(conn)
    if not has_vec:
        return  # sqlite-vec not installed; degrade gracefully

    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks
            USING vec0(embedding float[384])
    """)
    conn.commit()


def _migrate_v4(conn: sqlite3.Connection) -> None:
    """Backfill index inventory from existing semantic-search records."""
    marker = conn.execute(
        "SELECT value FROM config_kv WHERE key = 'schema_v4_backfilled'"
    ).fetchone()
    if marker is not None:
        return

    conn.execute("""
        INSERT INTO index_entries (
            storage_prefix, relative_path, content_hash, size_bytes, modified_ns,
            status, reason, last_seen_at, indexed_at
        )
        SELECT
            s3_prefix, relative_path, sha256_checksum, size_bytes, 0,
            'pending', 'migrated_sync_record', last_sync_at, NULL
        FROM files
        WHERE is_deleted = 0
        ON CONFLICT(storage_prefix, relative_path) DO NOTHING
    """)
    conn.execute("""
        INSERT INTO index_entries (
            storage_prefix, relative_path, content_hash, size_bytes, modified_ns,
            status, reason, last_seen_at, indexed_at
        )
        SELECT
            s3_prefix, relative_path, content_hash, 0, 0,
            'indexed', 'migrated', indexed_at, indexed_at
        FROM embeddings
        WHERE 1
        ON CONFLICT(storage_prefix, relative_path) DO UPDATE SET
            content_hash = excluded.content_hash,
            status = 'indexed',
            reason = 'migrated',
            indexed_at = excluded.indexed_at
    """)
    conn.execute(
        "INSERT INTO config_kv (key, value) VALUES ('schema_v4_backfilled', '1')"
    )
    conn.commit()


def _fts5_available(conn: sqlite3.Connection) -> bool:
    """Return True if this SQLite build can create FTS5 tables."""
    try:
        conn.execute("CREATE VIRTUAL TABLE temp._sahara_fts5_probe USING fts5(x)")
        conn.execute("DROP TABLE temp._sahara_fts5_probe")
        return True
    except sqlite3.OperationalError:
        return False


def _migrate_v5(conn: sqlite3.Connection) -> None:
    """Create the chunks_fts keyword index plus sync triggers (idempotent).

    chunks_fts is an external-content FTS5 table over chunks.chunk_text; the
    triggers keep it in sync with every insert, update and delete on chunks.
    If FTS5 is unavailable the migration is skipped and keyword search is off.
    """
    exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE name = 'chunks_fts'"
    ).fetchone()
    marker = conn.execute(
        "SELECT value FROM config_kv WHERE key = 'schema_v5_fts'"
    ).fetchone()
    if exists is not None and marker is not None:
        return
    if not _fts5_available(conn):
        return  # FTS5 not compiled in; degrade gracefully

    conn.executescript("""
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            chunk_text, content='chunks', content_rowid='id'
        );

        CREATE TRIGGER IF NOT EXISTS chunks_fts_ai AFTER INSERT ON chunks BEGIN
            INSERT INTO chunks_fts (rowid, chunk_text)
            VALUES (new.id, new.chunk_text);
        END;

        CREATE TRIGGER IF NOT EXISTS chunks_fts_ad AFTER DELETE ON chunks BEGIN
            INSERT INTO chunks_fts (chunks_fts, rowid, chunk_text)
            VALUES ('delete', old.id, old.chunk_text);
        END;

        CREATE TRIGGER IF NOT EXISTS chunks_fts_au AFTER UPDATE ON chunks BEGIN
            INSERT INTO chunks_fts (chunks_fts, rowid, chunk_text)
            VALUES ('delete', old.id, old.chunk_text);
            INSERT INTO chunks_fts (rowid, chunk_text)
            VALUES (new.id, new.chunk_text);
        END;
    """)
    conn.execute("INSERT INTO chunks_fts (chunks_fts) VALUES ('rebuild')")
    conn.execute(
        "INSERT INTO config_kv (key, value) VALUES ('schema_v5_fts', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    conn.commit()


class StateDB:
    """Manages the local SQLite state database for Sahara.

    Supports use as a context manager:

        with StateDB(db_path) as db:
            record = db.get_file("docs/report.pdf")
    """

    def __init__(self, db_path: Path | None = None) -> None:
        self._path = db_path or DB_PATH
        self._conn: sqlite3.Connection | None = None
        self._vec_loaded = False

    @property
    def path(self) -> Path:
        """Filesystem path backing this state database."""
        return self._path

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connect(self) -> StateDB:
        """Open the database connection and initialise the schema."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        init_lock = self._path.with_name(f"{self._path.name}.init.lock")
        try:
            with FileLock(str(init_lock)):
                self._vec_loaded = _try_load_sqlite_vec(conn)
                _apply_pragmas(conn)
                # Run v2 migration before schema indexes reference new columns.
                _migrate_v2(conn)
                conn.executescript(_SCHEMA_SQL)
                conn.commit()
                _migrate_v3(conn)
                _migrate_v4(conn)
                _migrate_v5(conn)
        except Exception:
            conn.close()
            raise
        self._conn = conn
        return self

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> StateDB:
        return self.connect()

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("StateDB is not connected. Call connect() first.")
        return self._conn

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager that commits on success, rolls back on exception."""
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ------------------------------------------------------------------
    # files table
    # ------------------------------------------------------------------

    def upsert_file(self, record: FileRecord, s3_prefix: str = "") -> None:
        """Insert or replace a FileRecord in the files table."""
        sql = """
        INSERT INTO files (
            s3_prefix, relative_path, sha256_checksum, size_bytes, tier, s3_etag,
            last_sync_at, local_modified_at, remote_modified_at,
            archived_at, restore_job_id, restore_expires_at, is_deleted
        ) VALUES (
            :s3_prefix, :relative_path, :sha256_checksum, :size_bytes, :tier, :s3_etag,
            :last_sync_at, :local_modified_at, :remote_modified_at,
            :archived_at, :restore_job_id, :restore_expires_at, :is_deleted
        )
        ON CONFLICT(s3_prefix, relative_path) DO UPDATE SET
            sha256_checksum    = excluded.sha256_checksum,
            size_bytes         = excluded.size_bytes,
            tier               = excluded.tier,
            s3_etag            = excluded.s3_etag,
            last_sync_at       = excluded.last_sync_at,
            local_modified_at  = excluded.local_modified_at,
            remote_modified_at = excluded.remote_modified_at,
            archived_at        = excluded.archived_at,
            restore_job_id     = excluded.restore_job_id,
            restore_expires_at = excluded.restore_expires_at,
            is_deleted         = excluded.is_deleted
        """

        def _iso(dt: datetime.datetime | None) -> str | None:
            return dt.isoformat() if dt is not None else None

        params = {
            "s3_prefix": s3_prefix,
            "relative_path": record.relative_path,
            "sha256_checksum": record.sha256_checksum,
            "size_bytes": record.size_bytes,
            "tier": record.tier,
            "s3_etag": record.s3_etag,
            "last_sync_at": record.last_sync_at.isoformat(),
            "local_modified_at": record.local_modified_at.isoformat(),
            "remote_modified_at": record.remote_modified_at.isoformat(),
            "archived_at": _iso(record.archived_at),
            "restore_job_id": record.restore_job_id,
            "restore_expires_at": _iso(record.restore_expires_at),
            "is_deleted": int(record.is_deleted),
        }
        with self.transaction():
            self.conn.execute(sql, params)

    def get_file(self, relative_path: str, s3_prefix: str = "") -> FileRecord | None:
        """Retrieve a single FileRecord by relative path."""
        row = self.conn.execute(
            "SELECT * FROM files WHERE s3_prefix = ? AND relative_path = ?",
            (s3_prefix, relative_path),
        ).fetchone()
        if row is None:
            return None
        return _row_to_file_record(row)

    def delete_file(self, relative_path: str, s3_prefix: str = "") -> None:
        """Hard-delete a row from the files table."""
        with self.transaction():
            self.conn.execute(
                "DELETE FROM files WHERE s3_prefix = ? AND relative_path = ?",
                (s3_prefix, relative_path),
            )

    def mark_deleted(self, relative_path: str, s3_prefix: str = "") -> None:
        """Soft-delete: set is_deleted = 1."""
        with self.transaction():
            self.conn.execute(
                "UPDATE files SET is_deleted = 1 "
                "WHERE s3_prefix = ? AND relative_path = ?",
                (s3_prefix, relative_path),
            )

    def list_files(
        self, include_deleted: bool = False, s3_prefix: str = ""
    ) -> list[FileRecord]:
        """Return all tracked files for the given s3_prefix."""
        if include_deleted:
            rows = self.conn.execute(
                "SELECT * FROM files WHERE s3_prefix = ?", (s3_prefix,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM files WHERE s3_prefix = ? AND is_deleted = 0",
                (s3_prefix,),
            ).fetchall()
        return [_row_to_file_record(r) for r in rows]

    def list_storage_ownership_prefixes(self) -> list[str]:
        """Return prefixes with retained file or storage-residency state."""
        rows = self.conn.execute(
            "SELECT s3_prefix AS storage_prefix FROM files "
            "UNION SELECT storage_prefix FROM storage_residency "
            "ORDER BY storage_prefix"
        ).fetchall()
        return [row["storage_prefix"] for row in rows]

    def list_files_by_tier(
        self, tier: StorageTier, s3_prefix: str = ""
    ) -> list[FileRecord]:
        """Return files of a specific storage tier."""
        rows = self.conn.execute(
            "SELECT * FROM files WHERE s3_prefix = ? AND tier = ? AND is_deleted = 0",
            (s3_prefix, tier),
        ).fetchall()
        return [_row_to_file_record(r) for r in rows]

    def list_files_by_sha256(
        self, sha256: str, s3_prefix: str = ""
    ) -> list[FileRecord]:
        """Find all files with a given SHA-256 checksum."""
        rows = self.conn.execute(
            "SELECT * FROM files "
            "WHERE s3_prefix = ? AND sha256_checksum = ? AND is_deleted = 0",
            (s3_prefix, sha256),
        ).fetchall()
        return [_row_to_file_record(r) for r in rows]

    def get_total_size_by_tier(self, s3_prefix: str | None = None) -> dict[str, int]:
        """Return {tier: total_bytes} for all non-deleted files.

        If s3_prefix is provided, scopes to that prefix only.
        If s3_prefix is None, aggregates across all prefixes.
        """
        if s3_prefix is not None:
            rows = self.conn.execute(
                "SELECT tier, SUM(size_bytes) FROM files "
                "WHERE s3_prefix = ? AND is_deleted = 0 GROUP BY tier",
                (s3_prefix,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT tier, SUM(size_bytes) FROM files "
                "WHERE is_deleted = 0 GROUP BY tier"
            ).fetchall()
        return {row[0]: row[1] for row in rows}

    # ------------------------------------------------------------------
    # history table
    # ------------------------------------------------------------------

    def add_history(
        self,
        relative_path: str,
        operation: str,
        sha256: str | None = None,
        size_bytes: int | None = None,
        tier: str | None = None,
        details: str | None = None,
        s3_prefix: str = "",
    ) -> None:
        """Append an entry to the history log."""
        sql = """
        INSERT INTO history
            (s3_prefix, relative_path, operation, sha256, size_bytes, tier, occurred_at, details)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self.transaction():
            self.conn.execute(
                sql,
                (
                    s3_prefix,
                    relative_path,
                    operation,
                    sha256,
                    size_bytes,
                    tier,
                    datetime.datetime.now(datetime.UTC).isoformat(),
                    details,
                ),
            )

    def get_history(
        self,
        relative_path: str | None = None,
        limit: int = 100,
        s3_prefix: str | None = None,
    ) -> list[dict]:
        """Return history entries, optionally filtered by path and prefix."""
        conditions: list[str] = []
        params: list = []

        if s3_prefix is not None:
            conditions.append("s3_prefix = ?")
            params.append(s3_prefix)
        if relative_path:
            conditions.append("relative_path = ?")
            params.append(relative_path)

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params.append(limit)
        rows = self.conn.execute(
            f"SELECT * FROM history {where} ORDER BY occurred_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # pending_multipart table
    # ------------------------------------------------------------------

    def upsert_pending_multipart(
        self,
        relative_path: str,
        s3_key: str,
        upload_id: str,
        file_sha256: str,
        size_bytes: int,
        parts_json: str = "[]",
        s3_prefix: str = "",
    ) -> None:
        sql = """
        INSERT INTO pending_multipart
            (s3_prefix, relative_path, s3_key, upload_id, file_sha256, size_bytes, parts_json, started_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(s3_prefix, relative_path) DO UPDATE SET
            s3_key      = excluded.s3_key,
            upload_id   = excluded.upload_id,
            file_sha256 = excluded.file_sha256,
            size_bytes  = excluded.size_bytes,
            parts_json  = excluded.parts_json
        """
        with self.transaction():
            self.conn.execute(
                sql,
                (
                    s3_prefix,
                    relative_path,
                    s3_key,
                    upload_id,
                    file_sha256,
                    size_bytes,
                    parts_json,
                    datetime.datetime.now(datetime.UTC).isoformat(),
                ),
            )

    def get_pending_multipart(
        self, relative_path: str, s3_prefix: str = ""
    ) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM pending_multipart WHERE s3_prefix = ? AND relative_path = ?",
            (s3_prefix, relative_path),
        ).fetchone()
        return dict(row) if row else None

    def get_pending_multiparts(self, s3_prefix: str = "") -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM pending_multipart WHERE s3_prefix = ?", (s3_prefix,)
        ).fetchall()
        return [dict(r) for r in rows]

    def update_pending_multipart_parts(
        self, relative_path: str, parts_json: str, s3_prefix: str = ""
    ) -> None:
        with self.transaction():
            self.conn.execute(
                "UPDATE pending_multipart SET parts_json = ? "
                "WHERE s3_prefix = ? AND relative_path = ?",
                (parts_json, s3_prefix, relative_path),
            )

    def delete_pending_multipart(
        self, relative_path: str, s3_prefix: str = ""
    ) -> None:
        with self.transaction():
            self.conn.execute(
                "DELETE FROM pending_multipart WHERE s3_prefix = ? AND relative_path = ?",
                (s3_prefix, relative_path),
            )

    # ------------------------------------------------------------------
    # config_kv table
    # ------------------------------------------------------------------

    def get_config_value(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM config_kv WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_config_value(self, key: str, value: str) -> None:
        with self.transaction():
            self.conn.execute(
                "INSERT INTO config_kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def delete_config_value(self, key: str) -> None:
        with self.transaction():
            self.conn.execute("DELETE FROM config_kv WHERE key = ?", (key,))

    # ------------------------------------------------------------------
    # Restore-tracking helpers
    # ------------------------------------------------------------------

    def list_pending_restores(self, s3_prefix: str = "") -> list[FileRecord]:
        """Return all files with an active restore_job_id."""
        rows = self.conn.execute(
            "SELECT * FROM files "
            "WHERE s3_prefix = ? AND restore_job_id IS NOT NULL AND is_deleted = 0",
            (s3_prefix,),
        ).fetchall()
        return [_row_to_file_record(r) for r in rows]

    def list_expiring_restores(
        self, within_hours: int = 48, s3_prefix: str = ""
    ) -> list[FileRecord]:
        """Return HOT_TEMP files whose restore window expires soon."""
        cutoff = (
            datetime.datetime.now(datetime.UTC)
            + datetime.timedelta(hours=within_hours)
        ).isoformat()
        rows = self.conn.execute(
            "SELECT * FROM files "
            "WHERE s3_prefix = ? AND tier = 'HOT_TEMP' "
            "AND restore_expires_at <= ? AND is_deleted = 0",
            (s3_prefix, cutoff),
        ).fetchall()
        return [_row_to_file_record(r) for r in rows]

    # ------------------------------------------------------------------
    # sync_targets table
    # ------------------------------------------------------------------

    def add_sync_target(self, local_path: str, s3_prefix: str) -> None:
        """Register an additional folder for sync."""
        with self.transaction():
            self.conn.execute(
                "INSERT INTO sync_targets (local_path, s3_prefix, added_at) "
                "VALUES (?, ?, ?) ON CONFLICT(local_path) DO NOTHING",
                (
                    local_path,
                    s3_prefix,
                    datetime.datetime.now(datetime.UTC).isoformat(),
                ),
            )

    def remove_sync_target(self, local_path: str) -> None:
        """Unregister an additional sync folder."""
        with self.transaction():
            self.conn.execute(
                "DELETE FROM sync_targets WHERE local_path = ?", (local_path,)
            )

    def list_sync_targets(self) -> list[dict]:
        """Return all registered additional sync targets (excludes primary folder)."""
        rows = self.conn.execute(
            "SELECT id, local_path, s3_prefix, added_at "
            "FROM sync_targets ORDER BY added_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_sync_target_by_prefix(self, s3_prefix: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM sync_targets WHERE s3_prefix = ?", (s3_prefix,)
        ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # content_roots table
    # ------------------------------------------------------------------

    def upsert_content_root(
        self,
        local_path: str,
        storage_prefix: str,
        *,
        is_primary: bool = False,
        sync_enabled: bool = False,
    ) -> None:
        """Register a folder that Sahara indexes, optionally enabling sync."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        resolved = str(Path(local_path).expanduser().resolve())
        with self.transaction():
            existing = self.conn.execute(
                "SELECT id, is_primary, sync_enabled FROM content_roots "
                "WHERE local_path = ?",
                (resolved,),
            ).fetchone()
            if existing:
                self.conn.execute(
                    "UPDATE content_roots SET local_path = ?, storage_prefix = ?, "
                    "is_primary = ?, sync_enabled = ? WHERE id = ?",
                    (
                        resolved,
                        storage_prefix.strip("/"),
                        max(int(is_primary), existing["is_primary"]),
                        max(int(sync_enabled), existing["sync_enabled"]),
                        existing["id"],
                    ),
                )
            else:
                self.conn.execute(
                    "INSERT INTO content_roots "
                    "(local_path, storage_prefix, is_primary, sync_enabled, added_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        resolved,
                        storage_prefix.strip("/"),
                        int(is_primary),
                        int(sync_enabled),
                        now,
                    ),
                )

    def replace_primary_content_root(
        self,
        local_path: str,
        *,
        sync_enabled: bool,
        clear_index_prefixes: tuple[str, ...] = (),
        remove_sync_target: bool = False,
    ) -> None:
        """Atomically move or promote the unique primary content root."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        resolved = str(Path(local_path).expanduser().resolve())
        with self.transaction():
            for storage_prefix in dict.fromkeys(clear_index_prefixes):
                self._delete_index_for_prefix_in_transaction(storage_prefix)
            if remove_sync_target:
                self.conn.execute(
                    "DELETE FROM sync_targets WHERE local_path = ?",
                    (resolved,),
                )
            current = self.conn.execute(
                "SELECT id, local_path, sync_enabled FROM content_roots "
                "WHERE is_primary = 1"
            ).fetchone()
            target = self.conn.execute(
                "SELECT id, sync_enabled FROM content_roots WHERE local_path = ?",
                (resolved,),
            ).fetchone()

            if current is not None and current["local_path"] == resolved:
                self.conn.execute(
                    "UPDATE content_roots SET sync_enabled = ? WHERE id = ?",
                    (
                        max(int(sync_enabled), current["sync_enabled"]),
                        current["id"],
                    ),
                )
                return

            if current is not None:
                self.conn.execute(
                    "DELETE FROM content_roots WHERE id = ?",
                    (current["id"],),
                )

            if target is not None:
                self.conn.execute(
                    "UPDATE content_roots SET storage_prefix = '', is_primary = 1, "
                    "sync_enabled = ? WHERE id = ?",
                    (
                        max(int(sync_enabled), target["sync_enabled"]),
                        target["id"],
                    ),
                )
            else:
                self.conn.execute(
                    "INSERT INTO content_roots "
                    "(local_path, storage_prefix, is_primary, sync_enabled, added_at) "
                    "VALUES (?, '', 1, ?, ?)",
                    (resolved, int(sync_enabled), now),
                )

    def remove_content_root(self, local_path: str) -> None:
        """Remove a non-primary content root registration."""
        with self.transaction():
            self.conn.execute(
                "DELETE FROM content_roots WHERE local_path = ? AND is_primary = 0",
                (str(Path(local_path).expanduser().resolve()),),
            )

    def unregister_content_root(
        self,
        local_path: str,
        storage_prefix: str,
    ) -> None:
        """Atomically remove a non-primary root and its searchable local state."""
        resolved = str(Path(local_path).expanduser().resolve())
        with self.transaction():
            root = self.conn.execute(
                "SELECT is_primary, storage_prefix FROM content_roots "
                "WHERE local_path = ?",
                (resolved,),
            ).fetchone()
            if root is None:
                raise ValueError(f"Folder not registered: {resolved}")
            if root["is_primary"]:
                raise ValueError("The primary folder cannot be removed.")
            if root["storage_prefix"] != storage_prefix:
                raise ValueError(
                    "Content root storage prefix changed during removal."
                )
            self.conn.execute(
                "DELETE FROM sync_targets WHERE local_path = ?",
                (resolved,),
            )
            self._delete_index_for_prefix_in_transaction(storage_prefix)
            self.conn.execute(
                "DELETE FROM content_roots WHERE local_path = ?",
                (resolved,),
            )

    def set_content_root_sync(self, local_path: str, enabled: bool) -> None:
        """Enable or disable storage sync for a content root."""
        with self.transaction():
            self.conn.execute(
                "UPDATE content_roots SET sync_enabled = ? WHERE local_path = ?",
                (
                    int(enabled),
                    str(Path(local_path).expanduser().resolve()),
                ),
            )

    def list_content_roots(self, *, sync_enabled: bool | None = None) -> list[dict]:
        """Return all indexed content roots, with the primary root first."""
        params: tuple[object, ...] = ()
        where = ""
        if sync_enabled is not None:
            where = "WHERE sync_enabled = ?"
            params = (int(sync_enabled),)
        rows = self.conn.execute(
            "SELECT id, local_path, storage_prefix, is_primary, sync_enabled, added_at "
            f"FROM content_roots {where} "
            "ORDER BY is_primary DESC, added_at ASC",
            params,
        ).fetchall()
        return [
            {
                **dict(row),
                "is_primary": bool(row["is_primary"]),
                "sync_enabled": bool(row["sync_enabled"]),
            }
            for row in rows
        ]

    def get_content_root(self, local_path: str) -> dict | None:
        """Return a content root by its resolved local path."""
        row = self.conn.execute(
            "SELECT id, local_path, storage_prefix, is_primary, sync_enabled, added_at "
            "FROM content_roots WHERE local_path = ?",
            (str(Path(local_path).expanduser().resolve()),),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["is_primary"] = bool(result["is_primary"])
        result["sync_enabled"] = bool(result["sync_enabled"])
        return result

    # ------------------------------------------------------------------
    # index_entries table
    # ------------------------------------------------------------------

    def upsert_index_entry(
        self,
        storage_prefix: str,
        relative_path: str,
        *,
        content_hash: str | None,
        size_bytes: int,
        modified_ns: int,
        status: str,
        reason: str | None = None,
        indexed_at: str | None = None,
    ) -> None:
        """Insert or update one file in the index inventory."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO index_entries (
                    storage_prefix, relative_path, content_hash, size_bytes,
                    modified_ns, status, reason, last_seen_at, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(storage_prefix, relative_path) DO UPDATE SET
                    content_hash = excluded.content_hash,
                    size_bytes = excluded.size_bytes,
                    modified_ns = excluded.modified_ns,
                    status = excluded.status,
                    reason = excluded.reason,
                    last_seen_at = excluded.last_seen_at,
                    indexed_at = COALESCE(excluded.indexed_at, index_entries.indexed_at)
                """,
                (
                    storage_prefix,
                    relative_path,
                    content_hash,
                    size_bytes,
                    modified_ns,
                    status,
                    reason,
                    now,
                    indexed_at,
                ),
            )

    def list_index_entries(
        self,
        *,
        storage_prefix: str | None = None,
        status: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Return index inventory rows with optional filters."""
        conditions: list[str] = []
        params: list[object] = []
        if storage_prefix is not None:
            conditions.append("storage_prefix = ?")
            params.append(storage_prefix)
        if status is not None:
            conditions.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT ?"
            params.append(max(0, limit))
        rows = self.conn.execute(
            "SELECT * FROM index_entries "
            f"{where} ORDER BY storage_prefix, relative_path{limit_sql}",
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def count_index_entries(
        self,
        *,
        storage_prefix: str | None = None,
        status: str | None = None,
    ) -> int:
        """Count index inventory rows with optional filters."""
        conditions: list[str] = []
        params: list[object] = []
        if storage_prefix is not None:
            conditions.append("storage_prefix = ?")
            params.append(storage_prefix)
        if status is not None:
            conditions.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        row = self.conn.execute(
            f"SELECT COUNT(*) FROM index_entries {where}", params
        ).fetchone()
        return row[0] if row else 0

    def mark_unseen_index_entries_missing(
        self, storage_prefix: str, seen_paths: set[str]
    ) -> list[str]:
        """Mark inventory rows absent from the latest scan as missing.

        Only rows newly found missing are updated and returned: rows already
        ``missing`` (from an earlier scan) and ``offloaded`` rows are left
        untouched, so each deleted file is reported and cleaned up once.
        """
        rows = self.conn.execute(
            "SELECT relative_path FROM index_entries "
            "WHERE storage_prefix = ? AND status NOT IN ('offloaded', 'missing')",
            (storage_prefix,),
        ).fetchall()
        missing = [row["relative_path"] for row in rows if row["relative_path"] not in seen_paths]
        if missing:
            now = datetime.datetime.now(datetime.UTC).isoformat()
            with self.transaction():
                self.conn.executemany(
                    "UPDATE index_entries SET status = 'missing', reason = 'not_found', "
                    "last_seen_at = ? WHERE storage_prefix = ? AND relative_path = ?",
                    [(now, storage_prefix, path) for path in missing],
                )
        return missing

    def delete_search_index_for_file(
        self, storage_prefix: str, relative_path: str
    ) -> None:
        """Remove all searchable data for a file that was truly deleted."""
        chunk_ids = self.delete_chunks_for_file(storage_prefix, relative_path)
        if chunk_ids and self.has_vec_table():
            self.delete_vec_chunks(chunk_ids)
        with self.transaction():
            self.conn.execute(
                "DELETE FROM embeddings WHERE s3_prefix = ? AND relative_path = ?",
                (storage_prefix, relative_path),
            )

    def delete_index_for_prefix(self, storage_prefix: str) -> None:
        """Remove inventory and searchable data for an entire content root."""
        with self.transaction():
            self._delete_index_for_prefix_in_transaction(storage_prefix)

    def _delete_index_for_prefix_in_transaction(
        self,
        storage_prefix: str,
    ) -> None:
        """Remove one prefix's search state inside the caller's transaction."""
        chunk_ids = [
            row["id"]
            for row in self.conn.execute(
                "SELECT id FROM chunks WHERE storage_prefix = ?",
                (storage_prefix,),
            ).fetchall()
        ]
        if chunk_ids and self.has_vec_table():
            for offset in range(0, len(chunk_ids), 500):
                batch = chunk_ids[offset : offset + 500]
                placeholders = ",".join("?" * len(batch))
                self.conn.execute(
                    f"DELETE FROM vec_chunks WHERE rowid IN ({placeholders})",
                    batch,
                )
        self.conn.execute(
            "DELETE FROM chunks WHERE storage_prefix = ?",
            (storage_prefix,),
        )
        self.conn.execute(
            "DELETE FROM embeddings WHERE s3_prefix = ?",
            (storage_prefix,),
        )
        self.conn.execute(
            "DELETE FROM index_entries WHERE storage_prefix = ?",
            (storage_prefix,),
        )

    def count_index_entries_by_status(self) -> dict[str, int]:
        """Return index inventory counts grouped by status."""
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS count FROM index_entries GROUP BY status "
            "ORDER BY count DESC"
        ).fetchall()
        return {row["status"]: row["count"] for row in rows}

    def count_unindexed_entries_by_extension(self) -> dict[str, int]:
        """Return non-indexed inventory rows grouped by extension."""
        rows = self.conn.execute(
            "SELECT relative_path FROM index_entries WHERE status != 'indexed'"
        ).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            suffix = Path(row["relative_path"]).suffix.lower() or "(none)"
            counts[suffix] = counts.get(suffix, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: item[1], reverse=True))

    # ------------------------------------------------------------------
    # storage_residency table
    # ------------------------------------------------------------------

    def set_storage_residency(
        self,
        storage_prefix: str,
        relative_path: str,
        *,
        local_state: str,
        remote_state: str,
    ) -> None:
        """Record whether a stored file is local, offloaded, or missing."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        offloaded_at = now if local_state == "offloaded" else None
        fetched_at = now if local_state == "present" else None
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO storage_residency (
                    storage_prefix, relative_path, local_state, remote_state,
                    offloaded_at, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(storage_prefix, relative_path) DO UPDATE SET
                    local_state = excluded.local_state,
                    remote_state = excluded.remote_state,
                    offloaded_at = COALESCE(
                        excluded.offloaded_at, storage_residency.offloaded_at
                    ),
                    fetched_at = COALESCE(
                        excluded.fetched_at, storage_residency.fetched_at
                    )
                """,
                (
                    storage_prefix,
                    relative_path,
                    local_state,
                    remote_state,
                    offloaded_at,
                    fetched_at,
                ),
            )

    def set_storage_lifecycle(
        self,
        storage_prefix: str,
        relative_path: str,
        *,
        local_state: str,
        remote_state: str,
        index_status: str,
        reason: str | None,
    ) -> None:
        """Update residency and index status in one database transaction."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        offloaded_at = now if local_state == "offloaded" else None
        fetched_at = now if local_state == "present" else None
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO storage_residency (
                    storage_prefix, relative_path, local_state, remote_state,
                    offloaded_at, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(storage_prefix, relative_path) DO UPDATE SET
                    local_state = excluded.local_state,
                    remote_state = excluded.remote_state,
                    offloaded_at = COALESCE(
                        excluded.offloaded_at, storage_residency.offloaded_at
                    ),
                    fetched_at = COALESCE(
                        excluded.fetched_at, storage_residency.fetched_at
                    )
                """,
                (
                    storage_prefix,
                    relative_path,
                    local_state,
                    remote_state,
                    offloaded_at,
                    fetched_at,
                ),
            )
            self.conn.execute(
                "UPDATE index_entries SET status = ?, reason = ? "
                "WHERE storage_prefix = ? AND relative_path = ?",
                (index_status, reason, storage_prefix, relative_path),
            )

    def get_storage_residency(
        self, storage_prefix: str, relative_path: str
    ) -> dict | None:
        """Return storage residency for one file."""
        row = self.conn.execute(
            "SELECT * FROM storage_residency "
            "WHERE storage_prefix = ? AND relative_path = ?",
            (storage_prefix, relative_path),
        ).fetchone()
        return dict(row) if row else None

    def set_index_entry_status(
        self,
        storage_prefix: str,
        relative_path: str,
        status: str,
        reason: str | None = None,
    ) -> None:
        """Update status for an existing inventory row."""
        with self.transaction():
            self.conn.execute(
                "UPDATE index_entries SET status = ?, reason = ? "
                "WHERE storage_prefix = ? AND relative_path = ?",
                (status, reason, storage_prefix, relative_path),
            )

    # ------------------------------------------------------------------
    # embeddings table (for semantic search)
    # ------------------------------------------------------------------

    def upsert_embedding(
        self,
        s3_prefix: str,
        relative_path: str,
        content_hash: str,
        embedding_json: str,
        snippet: str = "",
    ) -> None:
        """Insert or update an embedding record."""
        sql = """
        INSERT INTO embeddings
            (s3_prefix, relative_path, content_hash, embedding_json, snippet, indexed_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(s3_prefix, relative_path) DO UPDATE SET
            content_hash   = excluded.content_hash,
            embedding_json = excluded.embedding_json,
            snippet        = excluded.snippet,
            indexed_at     = excluded.indexed_at
        """
        with self.transaction():
            self.conn.execute(
                sql,
                (
                    s3_prefix,
                    relative_path,
                    content_hash,
                    embedding_json,
                    snippet,
                    datetime.datetime.now(datetime.UTC).isoformat(),
                ),
            )

    def get_embedding(self, s3_prefix: str, relative_path: str) -> dict | None:
        """Return the embedding record for a file, or None."""
        row = self.conn.execute(
            "SELECT * FROM embeddings WHERE s3_prefix = ? AND relative_path = ?",
            (s3_prefix, relative_path),
        ).fetchone()
        return dict(row) if row else None

    def list_embeddings(self, s3_prefix: str | None = None) -> list[dict]:
        """Return all embedding records, optionally filtered by s3_prefix."""
        if s3_prefix is not None:
            rows = self.conn.execute(
                "SELECT * FROM embeddings WHERE s3_prefix = ?", (s3_prefix,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM embeddings").fetchall()
        return [dict(r) for r in rows]

    def count_embeddings(self, s3_prefix: str | None = None) -> int:
        """Return the count of indexed files, optionally scoped to s3_prefix."""
        if s3_prefix is not None:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM embeddings WHERE s3_prefix = ?", (s3_prefix,)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()
        return row[0] if row else 0

    def count_tracked_files(self, s3_prefix: str | None = None) -> int:
        """Return the count of tracked non-deleted files."""
        if s3_prefix is not None:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM files WHERE s3_prefix = ? AND is_deleted = 0",
                (s3_prefix,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM files WHERE is_deleted = 0"
            ).fetchone()
        return row[0] if row else 0

    def list_unindexed_files(
        self, limit: int = 25, s3_prefix: str | None = None
    ) -> list[dict]:
        """Return tracked non-deleted files that do not have an embedding row."""
        conditions = ["f.is_deleted = 0", "e.relative_path IS NULL"]
        params: list[object] = []
        if s3_prefix is not None:
            conditions.append("f.s3_prefix = ?")
            params.append(s3_prefix)
        params.append(limit)
        rows = self.conn.execute(
            "SELECT f.s3_prefix, f.relative_path, f.size_bytes "
            "FROM files f "
            "LEFT JOIN embeddings e "
            "ON e.s3_prefix = f.s3_prefix AND e.relative_path = f.relative_path "
            f"WHERE {' AND '.join(conditions)} "
            "ORDER BY f.relative_path LIMIT ?",
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def count_unindexed_by_extension(self, s3_prefix: str | None = None) -> dict[str, int]:
        """Return unindexed tracked files grouped by lowercase file extension."""
        conditions = ["f.is_deleted = 0", "e.relative_path IS NULL"]
        params: list[object] = []
        if s3_prefix is not None:
            conditions.append("f.s3_prefix = ?")
            params.append(s3_prefix)
        rows = self.conn.execute(
            "SELECT f.relative_path "
            "FROM files f "
            "LEFT JOIN embeddings e "
            "ON e.s3_prefix = f.s3_prefix AND e.relative_path = f.relative_path "
            f"WHERE {' AND '.join(conditions)}",
            params,
        ).fetchall()

        counts: dict[str, int] = {}
        for row in rows:
            suffix = Path(row["relative_path"]).suffix.lower() or "(none)"
            counts[suffix] = counts.get(suffix, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: item[1], reverse=True))

    # ------------------------------------------------------------------
    # memory_items table (rebuildable Markdown metadata cache)
    # ------------------------------------------------------------------

    def upsert_memory_item(self, item: dict) -> None:
        """Insert or update one rebuildable memory metadata row."""
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO memory_items (
                    memory_id, storage_prefix, relative_path, created_at,
                    updated_at, title, source_type, source_url, source_id,
                    canonical_url, tags_json, content_hash, idempotency_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(memory_id) DO UPDATE SET
                    storage_prefix = excluded.storage_prefix,
                    relative_path = excluded.relative_path,
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at,
                    title = excluded.title,
                    source_type = excluded.source_type,
                    source_url = excluded.source_url,
                    source_id = excluded.source_id,
                    canonical_url = excluded.canonical_url,
                    tags_json = excluded.tags_json,
                    content_hash = excluded.content_hash,
                    idempotency_key = excluded.idempotency_key
                """,
                (
                    item["memory_id"],
                    item["storage_prefix"],
                    item["relative_path"],
                    item["created_at"],
                    item["updated_at"],
                    item["title"],
                    item["source_type"],
                    item.get("source_url", ""),
                    item.get("source_id", ""),
                    item.get("canonical_url", ""),
                    json.dumps(item.get("tags", [])),
                    item["content_hash"],
                    item.get("idempotency_key", ""),
                ),
            )

    def replace_memory_items(self, items: list[dict]) -> None:
        """Atomically replace the rebuildable memory metadata cache."""
        with self.transaction():
            self.conn.execute("DELETE FROM memory_items")
            self.conn.executemany(
                """
                INSERT INTO memory_items (
                    memory_id, storage_prefix, relative_path, created_at,
                    updated_at, title, source_type, source_url, source_id,
                    canonical_url, tags_json, content_hash, idempotency_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        item["memory_id"],
                        item["storage_prefix"],
                        item["relative_path"],
                        item["created_at"],
                        item["updated_at"],
                        item["title"],
                        item["source_type"],
                        item.get("source_url", ""),
                        item.get("source_id", ""),
                        item.get("canonical_url", ""),
                        json.dumps(item.get("tags", [])),
                        item["content_hash"],
                        item.get("idempotency_key", ""),
                    )
                    for item in items
                ],
            )

    @staticmethod
    def _memory_row(row: sqlite3.Row) -> dict:
        result = dict(row)
        result["tags"] = tuple(json.loads(result.pop("tags_json")))
        return result

    def get_memory_item(self, memory_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM memory_items WHERE memory_id = ?",
            (memory_id,),
        ).fetchone()
        return self._memory_row(row) if row else None

    def get_memory_item_by_path(
        self, storage_prefix: str, relative_path: str
    ) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM memory_items "
            "WHERE storage_prefix = ? AND relative_path = ?",
            (storage_prefix, relative_path),
        ).fetchone()
        return self._memory_row(row) if row else None

    def list_memory_items(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM memory_items ORDER BY updated_at DESC, memory_id"
        ).fetchall()
        return [self._memory_row(row) for row in rows]

    def count_memory_items(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM memory_items").fetchone()
        return row[0] if row else 0

    def find_duplicate_memory(
        self,
        *,
        source_type: str,
        source_id: str,
        canonical_url: str,
        content_hash: str,
        idempotency_key: str,
    ) -> dict | None:
        conditions = ["content_hash = ?"]
        params: list[str] = [content_hash]
        if idempotency_key:
            conditions.insert(0, "idempotency_key = ?")
            params.insert(0, idempotency_key)
        if source_id:
            conditions.insert(0, "(source_type = ? AND source_id = ?)")
            params[0:0] = [source_type, source_id]
        if canonical_url:
            conditions.insert(0, "canonical_url = ?")
            params.insert(0, canonical_url)
        row = self.conn.execute(
            "SELECT * FROM memory_items WHERE "
            + " OR ".join(conditions)
            + " ORDER BY created_at LIMIT 1",
            params,
        ).fetchone()
        return self._memory_row(row) if row else None

    def begin_mcp_memory_audit(
        self,
        *,
        source_type: str,
        idempotency_key_hash: str,
    ) -> int:
        """Start a metadata-only audit event for an MCP capture request."""
        with self.transaction():
            cursor = self.conn.execute(
                """
                INSERT INTO mcp_memory_audit (
                    requested_at, outcome, source_type, idempotency_key_hash
                ) VALUES (?, 'requested', ?, ?)
                """,
                (
                    datetime.datetime.now(datetime.UTC).isoformat(),
                    source_type,
                    idempotency_key_hash,
                ),
            )
        if cursor.lastrowid is None:
            raise RuntimeError("Could not create MCP memory audit event")
        return cursor.lastrowid

    def finish_mcp_memory_audit(
        self,
        audit_id: int,
        *,
        outcome: str,
        memory_id: str | None = None,
        details: str | None = None,
    ) -> None:
        """Finish one MCP capture audit event without storing captured text."""
        with self.transaction():
            cursor = self.conn.execute(
                """
                UPDATE mcp_memory_audit
                SET completed_at = ?, outcome = ?, memory_id = ?, details = ?
                WHERE id = ?
                """,
                (
                    datetime.datetime.now(datetime.UTC).isoformat(),
                    outcome,
                    memory_id,
                    details,
                    audit_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("MCP memory audit event is missing")

    def list_mcp_memory_audit(self, limit: int = 100) -> list[dict]:
        """Return recent metadata-only MCP memory audit events."""
        rows = self.conn.execute(
            "SELECT * FROM mcp_memory_audit "
            "ORDER BY requested_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def record_egress_event(
        self,
        *,
        provider: str,
        model: str | None,
        destination: str | None,
        query: str,
        sources: list[dict],
        char_count: int,
        est_tokens: int,
        outcome: str,
        details: str | None = None,
    ) -> int:
        """Record one metadata-only answer-provider egress event.

        Only storage_prefix, relative_path and chunk_id are kept per source;
        snippet and context text are never stored.
        """
        if outcome not in EGRESS_OUTCOMES:
            raise ValueError(f"outcome must be one of {', '.join(EGRESS_OUTCOMES)}")
        kept = [
            {
                "storage_prefix": src.get("storage_prefix"),
                "relative_path": src.get("relative_path"),
                "chunk_id": src.get("chunk_id"),
            }
            for src in sources
        ]
        with self.transaction():
            cursor = self.conn.execute(
                """
                INSERT INTO egress_audit (
                    requested_at, provider, model, destination, query,
                    sources_json, char_count, est_tokens, outcome, details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    datetime.datetime.now(datetime.UTC).isoformat(),
                    provider,
                    model,
                    destination,
                    query[:EGRESS_QUERY_LIMIT],
                    json.dumps(kept),
                    char_count,
                    est_tokens,
                    outcome,
                    details,
                ),
            )
        if cursor.lastrowid is None:
            raise RuntimeError("Could not record egress event")
        return cursor.lastrowid

    def list_egress_events(self, limit: int = 20) -> list[dict]:
        """Return recent egress events, newest first, with sources decoded."""
        rows = self.conn.execute(
            "SELECT * FROM egress_audit ORDER BY requested_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        events = []
        for row in rows:
            event = dict(row)
            event["sources"] = json.loads(event.pop("sources_json"))
            events.append(event)
        return events

    def create_mobile_device(
        self,
        *,
        device_id: str,
        name: str,
        token_hash: str,
        scopes: tuple[str, ...],
    ) -> None:
        """Store one paired mobile device with a hashed bearer token."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO mobile_devices (
                    device_id, name, token_hash, scopes_json, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    device_id,
                    name,
                    token_hash,
                    json.dumps(list(scopes)),
                    now,
                ),
            )

    def get_mobile_device_by_hash(self, token_hash: str) -> dict | None:
        """Return one active mobile device by hashed token."""
        row = self.conn.execute(
            """
            SELECT * FROM mobile_devices
            WHERE token_hash = ? AND revoked_at IS NULL
            """,
            (token_hash,),
        ).fetchone()
        if row is None:
            return None
        device = dict(row)
        device["scopes"] = tuple(json.loads(device["scopes_json"]))
        return device

    def list_mobile_devices(self, *, include_revoked: bool = False) -> list[dict]:
        """Return paired mobile devices without exposing token hashes."""
        where = "" if include_revoked else "WHERE revoked_at IS NULL"
        rows = self.conn.execute(
            "SELECT device_id, name, scopes_json, created_at, revoked_at, last_used_at "
            f"FROM mobile_devices {where} ORDER BY created_at DESC"
        ).fetchall()
        devices: list[dict] = []
        for row in rows:
            device = dict(row)
            device["scopes"] = tuple(json.loads(device.pop("scopes_json")))
            devices.append(device)
        return devices

    def revoke_mobile_device(self, identifier: str) -> bool:
        """Revoke one mobile device by id or name."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        with self.transaction():
            cursor = self.conn.execute(
                """
                UPDATE mobile_devices
                SET revoked_at = COALESCE(revoked_at, ?)
                WHERE device_id = ? OR name = ?
                """,
                (now, identifier, identifier),
            )
        return cursor.rowcount > 0

    def mark_mobile_device_used(self, device_id: str) -> None:
        """Update last-used metadata for a mobile device."""
        with self.transaction():
            self.conn.execute(
                "UPDATE mobile_devices SET last_used_at = ? WHERE device_id = ?",
                (datetime.datetime.now(datetime.UTC).isoformat(), device_id),
            )

    def begin_mobile_memory_audit(
        self,
        *,
        scope: str,
        source_type: str,
        idempotency_key_hash: str,
        device_id: str | None = None,
        device_name: str | None = None,
        client_addr: str = "",
    ) -> int:
        """Start a metadata-only audit event for a mobile API request."""
        with self.transaction():
            cursor = self.conn.execute(
                """
                INSERT INTO mobile_memory_audit (
                    requested_at, outcome, device_id, device_name, scope,
                    source_type, idempotency_key_hash, client_addr
                ) VALUES (?, 'requested', ?, ?, ?, ?, ?, ?)
                """,
                (
                    datetime.datetime.now(datetime.UTC).isoformat(),
                    device_id,
                    device_name,
                    scope,
                    source_type,
                    idempotency_key_hash,
                    client_addr,
                ),
            )
        if cursor.lastrowid is None:
            raise RuntimeError("Could not create mobile memory audit event")
        return cursor.lastrowid

    def finish_mobile_memory_audit(
        self,
        audit_id: int,
        *,
        outcome: str,
        memory_id: str | None = None,
        details: str | None = None,
    ) -> None:
        """Finish one mobile API audit event without storing captured text."""
        with self.transaction():
            cursor = self.conn.execute(
                """
                UPDATE mobile_memory_audit
                SET completed_at = ?, outcome = ?, memory_id = ?, details = ?
                WHERE id = ?
                """,
                (
                    datetime.datetime.now(datetime.UTC).isoformat(),
                    outcome,
                    memory_id,
                    details,
                    audit_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("Mobile memory audit event is missing")

    def list_mobile_memory_audit(self, limit: int = 100) -> list[dict]:
        """Return recent metadata-only mobile API audit events."""
        rows = self.conn.execute(
            "SELECT * FROM mobile_memory_audit "
            "ORDER BY requested_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def prepare_memory_delete(
        self,
        token: str,
        memory_id: str,
        storage_prefix: str,
        relative_path: str,
        staged_relative_path: str,
    ) -> None:
        """Record a delete intent before moving its authoritative Markdown."""
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO memory_delete_journal (
                    token, memory_id, storage_prefix, relative_path,
                    staged_relative_path, state, created_at
                ) VALUES (?, ?, ?, ?, ?, 'prepared', ?)
                """,
                (
                    token,
                    memory_id,
                    storage_prefix,
                    relative_path,
                    staged_relative_path,
                    datetime.datetime.now(datetime.UTC).isoformat(),
                ),
            )

    def list_memory_delete_journal(self) -> list[dict]:
        """Return unfinished memory deletes in creation order."""
        rows = self.conn.execute(
            "SELECT * FROM memory_delete_journal ORDER BY created_at, token"
        ).fetchall()
        return [dict(row) for row in rows]

    def finish_memory_delete(self, token: str) -> None:
        """Remove a recovered or fully cleaned delete journal entry."""
        with self.transaction():
            self.conn.execute(
                "DELETE FROM memory_delete_journal WHERE token = ?",
                (token,),
            )

    def delete_memory_item_and_index(
        self,
        memory_id: str,
        storage_prefix: str,
        relative_path: str,
        *,
        delete_token: str | None = None,
    ) -> None:
        """Atomically remove catalog, inventory, and semantic-search state."""
        with self.transaction():
            chunk_ids = [
                row["id"]
                for row in self.conn.execute(
                    "SELECT id FROM chunks "
                    "WHERE storage_prefix = ? AND relative_path = ?",
                    (storage_prefix, relative_path),
                ).fetchall()
            ]
            if chunk_ids and self.has_vec_table():
                for offset in range(0, len(chunk_ids), 500):
                    batch = chunk_ids[offset : offset + 500]
                    placeholders = ",".join("?" * len(batch))
                    self.conn.execute(
                        f"DELETE FROM vec_chunks WHERE rowid IN ({placeholders})",
                        batch,
                    )
            self.conn.execute(
                "DELETE FROM chunks WHERE storage_prefix = ? AND relative_path = ?",
                (storage_prefix, relative_path),
            )
            self.conn.execute(
                "DELETE FROM embeddings WHERE s3_prefix = ? AND relative_path = ?",
                (storage_prefix, relative_path),
            )
            self.conn.execute(
                "DELETE FROM index_entries "
                "WHERE storage_prefix = ? AND relative_path = ?",
                (storage_prefix, relative_path),
            )
            self.conn.execute(
                "DELETE FROM memory_items WHERE memory_id = ?",
                (memory_id,),
            )
            if delete_token is not None:
                cursor = self.conn.execute(
                    "UPDATE memory_delete_journal SET state = 'committed' "
                    "WHERE token = ? AND state = 'prepared'",
                    (delete_token,),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Memory delete journal entry is missing")

    # ------------------------------------------------------------------
    # chunks table (chunked semantic search)
    # ------------------------------------------------------------------

    def upsert_chunk(
        self,
        storage_prefix: str,
        relative_path: str,
        chunk_index: int,
        content_hash: str,
        chunk_text: str,
    ) -> int:
        """Insert or replace a chunk row. Returns the row id."""
        sql = """
        INSERT INTO chunks
            (storage_prefix, relative_path, chunk_index, content_hash, chunk_text, indexed_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(storage_prefix, relative_path, chunk_index) DO UPDATE SET
            content_hash = excluded.content_hash,
            chunk_text   = excluded.chunk_text,
            indexed_at   = excluded.indexed_at
        RETURNING id
        """
        with self.transaction():
            row = self.conn.execute(
                sql,
                (
                    storage_prefix,
                    relative_path,
                    chunk_index,
                    content_hash,
                    chunk_text,
                    datetime.datetime.now(datetime.UTC).isoformat(),
                ),
            ).fetchone()
        return row[0]

    def delete_chunks_for_file(self, storage_prefix: str, relative_path: str) -> list[int]:
        """Delete all chunks for a file. Returns the deleted chunk ids."""
        rows = self.conn.execute(
            "SELECT id FROM chunks WHERE storage_prefix = ? AND relative_path = ?",
            (storage_prefix, relative_path),
        ).fetchall()
        ids = [r[0] for r in rows]
        if ids:
            with self.transaction():
                self.conn.execute(
                    "DELETE FROM chunks WHERE storage_prefix = ? AND relative_path = ?",
                    (storage_prefix, relative_path),
                )
        return ids

    def get_chunk_content_hash(
        self, storage_prefix: str, relative_path: str
    ) -> str | None:
        """Return the content_hash of the first chunk for a file, or None."""
        row = self.conn.execute(
            "SELECT content_hash FROM chunks "
            "WHERE storage_prefix = ? AND relative_path = ? AND chunk_index = 0",
            (storage_prefix, relative_path),
        ).fetchone()
        return row[0] if row else None

    def get_chunk(self, chunk_id: int) -> dict | None:
        """Return one indexed chunk by id, or None."""
        row = self.conn.execute(
            "SELECT id, storage_prefix, relative_path, chunk_index, content_hash, "
            "chunk_text, indexed_at FROM chunks WHERE id = ?",
            (chunk_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_file_chunks(
        self, storage_prefix: str, relative_path: str, limit: int | None = None
    ) -> list[dict]:
        """Return the indexed chunks of one file, in chunk_index order."""
        rows = self.conn.execute(
            "SELECT id, chunk_index, chunk_text FROM chunks "
            "WHERE storage_prefix = ? AND relative_path = ? ORDER BY chunk_index LIMIT ?",
            (storage_prefix, relative_path, -1 if limit is None else max(0, limit)),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_index_entry(self, storage_prefix: str, relative_path: str) -> dict | None:
        """Return one index inventory row, or None."""
        row = self.conn.execute(
            "SELECT * FROM index_entries WHERE storage_prefix = ? AND relative_path = ?",
            (storage_prefix, relative_path),
        ).fetchone()
        return dict(row) if row else None

    def upsert_vec_chunk(self, chunk_id: int, embedding: bytes) -> None:
        """Insert or replace a vec0 row. embedding must be float32 bytes."""
        self.conn.execute(
            "INSERT OR REPLACE INTO vec_chunks (rowid, embedding) VALUES (?, ?)",
            (chunk_id, embedding),
        )
        self.conn.commit()

    def delete_vec_chunks(self, chunk_ids: list[int]) -> None:
        """Delete vec0 rows by rowid."""
        if not chunk_ids:
            return
        placeholders = ",".join("?" * len(chunk_ids))
        with self.transaction():
            self.conn.execute(
                f"DELETE FROM vec_chunks WHERE rowid IN ({placeholders})", chunk_ids
            )

    def vec_knn_search(
        self,
        query_embedding: bytes,
        k: int,
        storage_prefix: str | None = None,
    ) -> list[dict]:
        """Run KNN search via sqlite-vec. Returns rows with chunk metadata + distance."""
        sql = """
            SELECT c.id, c.storage_prefix, c.relative_path, c.chunk_index,
                   c.chunk_text, c.content_hash, v.distance
            FROM vec_chunks v
            JOIN chunks c ON c.id = v.rowid
            WHERE v.embedding MATCH ?
              AND k = ?
            ORDER BY v.distance
        """
        rows = self.conn.execute(sql, (query_embedding, k)).fetchall()
        results = [dict(r) for r in rows]
        if storage_prefix is not None:
            results = [r for r in results if r["storage_prefix"] == storage_prefix]
        return results

    def has_vec_table(self) -> bool:
        """Return True if vec_chunks exists and the vec0 module is loaded here.

        A database created by a Python that could load sqlite-vec keeps its
        vec_chunks table; a Python that cannot load the extension must not
        touch it (every statement would fail with "no such module: vec0").
        """
        if not self._vec_loaded:
            return False
        row = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'vec_chunks'"
        ).fetchone()
        return row is not None

    def has_fts_table(self) -> bool:
        """Return True if the chunks_fts keyword index exists."""
        row = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'chunks_fts'"
        ).fetchone()
        return row is not None

    def fts_keyword_search(
        self,
        fts_query: str,
        k: int,
        storage_prefix: str | None = None,
        candidate_paths: set[str] | None = None,
    ) -> list[dict]:
        """Run an FTS5 BM25 query over chunk text, best match first.

        ``fts_query`` must already be valid FTS5 syntax (see
        ``sahara.search.hybrid.build_fts_query``). Returns chunk rows with
        ``id``, ``storage_prefix``, ``relative_path``, ``chunk_text`` and
        ``rank`` (bm25, lower is better). Returns [] when the index is missing,
        the query is empty or FTS5 rejects it.
        """
        if not fts_query or candidate_paths == set() or not self.has_fts_table():
            return []
        sql = """
            SELECT c.id, c.storage_prefix, c.relative_path, c.chunk_index,
                   c.chunk_text, bm25(chunks_fts) AS rank
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
        """
        params: list[object] = [fts_query]
        if storage_prefix is not None:
            sql += " AND c.storage_prefix = ?"
            params.append(storage_prefix)
        if candidate_paths is not None:
            sql += " AND c.relative_path IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(sorted(candidate_paths)))
        sql += " ORDER BY rank LIMIT ?"
        params.append(max(1, k))
        try:
            rows = self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]

    def count_chunks(self, storage_prefix: str | None = None) -> int:
        """Return the total number of indexed chunks."""
        if storage_prefix is not None:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM chunks WHERE storage_prefix = ?",
                (storage_prefix,),
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()
        return row[0] if row else 0

    def latest_chunk_indexed_at(self, storage_prefix: str | None = None) -> str | None:
        """Return the latest chunk indexed_at timestamp, optionally scoped by prefix."""
        if storage_prefix is not None:
            row = self.conn.execute(
                "SELECT MAX(indexed_at) FROM chunks WHERE storage_prefix = ?",
                (storage_prefix,),
            ).fetchone()
        else:
            row = self.conn.execute("SELECT MAX(indexed_at) FROM chunks").fetchone()
        return row[0] if row and row[0] else None
