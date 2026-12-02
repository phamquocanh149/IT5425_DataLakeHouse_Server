"""SQLAlchemy registry repository for the ingestion catalog (``ingestion.sqlite3``).

Only SQL and the local-registry commit path live here; object storage is handled by the
``s3`` package and the optimistic DB <-> object-storage orchestration by
``modules.catalog.service``.
"""

from __future__ import annotations

import logging
import threading

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from climate_platform.config import settings
from climate_platform.entity import registry as _registry  # noqa: F401  (populate metadata)
from climate_platform.entity.registry import ContentBlob, Observation, RegistryBase
from climate_platform.entity.view import FileMetadata
from climate_platform.repositories.database import (
    connection as db_connection,
    engine_for,
    retry_locked,
)

logger = logging.getLogger("climate_platform.catalog")
_INITIALIZED_DATABASES = set()
_INITIALIZE_LOCK = threading.Lock()


def _unique_index_columns(db):
    """Column tuples already covered by a unique index on ``observations``."""
    covered = set()
    for index in db.execute("PRAGMA index_list(observations)").fetchall():
        if not index["unique"]:
            continue
        columns = tuple(row["name"] for row in db.execute(f"PRAGMA index_info({index['name']})"))
        covered.add(columns)
    return covered


def _ensure_unique_constraints(db):
    """Add identity/current unique indexes to registries created by an older schema.

    ``create_all`` cannot alter an existing table, so migrated registries previously kept
    only application-level protection. Duplicates fail closed rather than silently running
    without the invariant.
    """
    covered = _unique_index_columns(db)
    required = {
        "observations_identity_sha256": (
            "source",
            "source_date",
            "dataset_key",
            "sha256",
        ),
        "observations_identity_revision": (
            "source",
            "source_date",
            "dataset_key",
            "revision",
        ),
    }
    for name, columns in required.items():
        if columns in covered:
            continue
        try:
            db.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON observations ({', '.join(columns)})"
            )
        except IntegrityError as exc:
            raise RuntimeError(
                "Registry has duplicate observation identity rows; run reconciliation "
                "and remove duplicates before upgrading"
            ) from exc
    try:
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS one_current_revision "
            "ON observations (source, source_date, dataset_key) WHERE is_current=1"
        )
    except IntegrityError as exc:
        raise RuntimeError(
            "Registry has more than one current revision for a dataset identity; "
            "run reconciliation before upgrading"
        ) from exc


class MetadataManager:
    """Local SQLite registry; a short-lived connection per operation, never shared across threads."""

    def __init__(self, metadata_dir=None):
        self.metadata_dir = metadata_dir or settings.metadata_path

    @property
    def db_path(self):
        return self.metadata_dir / "ingestion.sqlite3"

    def initialize(self):
        """Create/migrate once at startup (or explicitly in an offline CLI)."""
        self.metadata_dir.mkdir(parents=True, exist_ok=True)
        # First-open journal conversion can return SQLITE_BUSY immediately; bound retries
        # for concurrent initializers/processes.
        retry_locked(
            lambda: RegistryBase.metadata.create_all(
                engine_for(self.db_path, mode="rwc", busy_timeout=30)
            ),
            timeout=30,
        )
        with db_connection(self.db_path, busy_timeout=30) as db:
            version = db.execute("PRAGMA user_version").fetchone()["user_version"]
            if version not in (0, 1):
                raise RuntimeError("Unsupported registry schema version")
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(observations)").fetchall()
            }
            # Additive migration under a writer lock; legacy paths and blob records are retained.
            db.execute("BEGIN IMMEDIATE")
            text_columns = (
                "s3_bucket",
                "s3_object_key",
                "s3_version_id",
                "product",
                "region_rows_json",
            )
            integer_columns = ("observation_time", "slot", "rows", "expected_rows")
            for column in text_columns:
                if column not in columns:
                    db.execute(f"ALTER TABLE observations ADD COLUMN {column} TEXT")
            for column in integer_columns:
                if column not in columns:
                    db.execute(f"ALTER TABLE observations ADD COLUMN {column} INTEGER")
            # Indexes are idempotent DDL; create them for databases predating this schema.
            db.execute(
                "CREATE INDEX IF NOT EXISTS observation_source_product_time "
                "ON observations (source, product, observation_time)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS observation_feed_slot "
                "ON observations (dataset_key, slot)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS observation_received_at ON observations (received_at)"
            )
            _ensure_unique_constraints(db)
            db.execute("PRAGMA user_version=1")
            db.commit()

    def initialize_once(self):
        """Run schema creation/migration once per database path in this process."""
        path = str(self.db_path.resolve())
        with _INITIALIZE_LOCK:
            if path in _INITIALIZED_DATABASES:
                return
            self.initialize()
            _INITIALIZED_DATABASES.add(path)

    def connection(self):
        """Open an existing registry; requests never create or migrate schema."""
        return db_connection(self.db_path)

    def _state(self, db, identity, sha256, client_id):
        from fastapi import HTTPException

        current = (
            db.execute(
                select(Observation).where(
                    Observation.source == identity[0],
                    Observation.source_date == identity[1],
                    Observation.dataset_key == identity[2],
                    Observation.is_current == 1,
                )
            )
            .mappings()
            .first()
        )
        previous = (
            db.execute(
                select(Observation).where(
                    Observation.source == identity[0],
                    Observation.source_date == identity[1],
                    Observation.dataset_key == identity[2],
                    Observation.sha256 == sha256,
                )
            )
            .mappings()
            .first()
        )
        current = dict(current) if current else None
        previous = dict(previous) if previous else None
        if any(row and row["client_id"] != client_id for row in (current, previous)):
            raise HTTPException(403, "Dataset belongs to another identity")
        return current, previous

    def _insert(self, db, record):
        values = record.model_dump() if hasattr(record, "model_dump") else dict(record)
        values["is_current"] = int(bool(values.get("is_current", True)))
        db.execute(insert(Observation).values(**values))

    def state(self, identity, sha256, client_id):
        """Read the current/previous observation for a dataset identity in one snapshot.

        Opens a short read transaction so the two reads stay consistent; no object I/O.
        """
        with self.connection() as db:
            db.execute("BEGIN")
            return self._state(db, identity, sha256, client_id)

    def commit_published(self, record, identity, sha256, client_id, current, previous, size):
        """Atomically commit an already-published object as the new current revision.

        The DB transaction never spans object I/O: the caller publishes/verifies first and
        passes the closure of the state it read. Returns ``(committed, duplicate)``; a
        competing revision leaves ``committed`` false so the caller retries.
        """
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            latest, duplicate_row = self._state(db, identity, sha256, client_id)
            if previous:
                # Reconcile/migration/revision may have changed this receipt while the
                # caller's verify was in flight. Re-read and retry against the new mapping.
                if duplicate_row != previous:
                    return False, False
            else:
                if duplicate_row or latest != current:
                    return False, False
                db.execute(
                    sqlite_insert(ContentBlob)
                    .values(sha256=sha256, stored_path=record.stored_path, size_bytes=size)
                    .on_conflict_do_nothing(index_elements=[ContentBlob.sha256])
                )
                db.execute(
                    update(Observation)
                    .where(
                        Observation.source == identity[0],
                        Observation.source_date == identity[1],
                        Observation.dataset_key == identity[2],
                    )
                    .values(is_current=0)
                )
                db.execute(
                    sqlite_insert(ContentBlob)
                    .values(sha256=sha256, stored_path=record.stored_path, size_bytes=size)
                    .on_conflict_do_nothing(index_elements=[ContentBlob.sha256])
                )
                self._insert(db, record)
            db.commit()
        return True, previous is not None

    def resolve_raw(self, stored_path):
        """Resolve a legacy local Bronze path for offline migration tools only.

        Production never reads data from local disk; this lets the one-time legacy importer
        and reconciler read files written by older local-backend versions.
        """
        path = (settings.BASE_DIR / stored_path).resolve()
        path.relative_to(settings.bronze_path.resolve())
        return path

    def get_by_file_id(self, file_id):
        with self.connection() as db:
            row = (
                db.execute(select(Observation).where(Observation.file_id == file_id))
                .mappings()
                .first()
            )
            return FileMetadata(**dict(row)) if row else None

    @staticmethod
    def _scope(statement, source_filter, client_id, sources):
        """Apply the shared list filters in SQL so LIMIT/OFFSET paginate correctly."""
        if source_filter:
            statement = statement.where(Observation.source == source_filter)
        if client_id:
            statement = statement.where(Observation.client_id == client_id)
        if sources is not None:
            statement = statement.where(Observation.source.in_(list(sources)))
        return statement

    def list_all(
        self,
        source_filter=None,
        client_id=None,
        sources=None,
        *,
        read_only=False,
        limit=None,
        offset=0,
    ):
        """List observations newest-first; optional LIMIT/OFFSET for pagination.

        ``limit=None`` keeps the historical unpaginated behaviour. ``offset`` is applied
        even without ``limit`` so a caller can page a large result on its own.
        """
        statement = select(Observation)
        statement = self._scope(statement, source_filter, client_id, sources)
        # received_at ties are common after bulk ingestion; file_id is the PK, so adding it
        # as a tiebreaker makes LIMIT/OFFSET pages stable and stops rows overlapping pages.
        statement = statement.order_by(Observation.received_at.desc(), Observation.file_id.desc())
        if offset:
            statement = statement.offset(offset)
        if limit is not None:
            statement = statement.limit(limit)
        mode = "ro" if read_only else "rw"
        with db_connection(self.db_path, mode=mode) as db:
            rows = [dict(row) for row in db.execute(statement).mappings().all()]
        return [FileMetadata(**row) for row in rows]

    def count_all(self, source_filter=None, client_id=None, sources=None, *, read_only=False):
        """Total observations matching the same scope as ``list_all`` (for paging headers)."""
        statement = select(func.count()).select_from(Observation)
        statement = self._scope(statement, source_filter, client_id, sources)
        mode = "ro" if read_only else "rw"
        with db_connection(self.db_path, mode=mode) as db:
            return int(db.execute(statement).scalar_one())


metadata_manager = MetadataManager()
