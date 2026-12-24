"""SQLite adapter for `SessionStorePort` (ARCHITECTURE §4: session schema).

Full schema (sessions/turns/messages, all indexes) lands in migration v1
so `PRAGMA user_version = 1` denotes a complete store. Session verbs
(`create_session`, `ensure_session`, `update_options`, `rehome_native`)
and turn/message verbs (`begin_turn`, `append_message`, `finalize_turn`,
`sweep_stale_turns`) both live here. One `sqlite3.Connection` is shared
(`check_same_thread=False`) and every method serializes through a single
`threading.Lock` so compound read-then-write sequences (e.g.
`ensure_session`, `rehome_native`, `begin_turn`) stay atomic under
concurrent callers.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import quote

from yoyo import read_migrations
from yoyo.backends.core.sqlite3 import SQLiteBackend
from yoyo.connections import parse_uri

from tradewind.application.ports import SessionStorePort
from tradewind.domain.errors import (
    ConfigError,
    SessionExists,
    SessionNotFound,
    TurnInProgress,
)
from tradewind.domain.models import (
    CONTENT_SHAPE_VERSION,
    BackendName,
    Kind,
    NormalizedMessage,
    Role,
    SessionRow,
    SpawnKind,
    StoredMessage,
    TurnStatus,
    TurnUsage,
)

# The migration directory this adapter owns (spec 2026-09-03: tradewind owns
# its schema; the host supplies only the repository). Dialect-scoped -- a
# Postgres adapter gets `migrations/postgres/` when P-4 lands.
_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations" / "sqlite"

# yoyo's bookkeeping table, named explicitly rather than left at
# `_yoyo_migrations`: defense in depth for a store file a co-embedded
# library also migrates (unsupported, but silent if it happened -- yoyo keys
# migrations by filename-derived id, so a shared table would make the second
# library SKIP its own migrations and report success). Migration ids are
# `NNNN_tradewind_*` for the same reason.
_MIGRATION_TABLE = "_tradewind_yoyo_migrations"

_MEMORY_PATH = ":memory:"

_SESSION_COLUMNS = (
    "session_id, backend, profile, native_session_id, parent_session_id, "
    "spawn_kind, spawned_by_message_id, title, cwd, system_prompt, "
    "options_json, status, native_meta_json, native_history_json"
)

# `StoredMessage` column order (without `raw_json`); `include_raw=False`
# omits `raw_json` from the SELECT entirely rather than post-filtering it
# (NFR-1: don't pay to fetch and decode bytes the caller doesn't want).
_MESSAGE_COLUMNS_NO_RAW = (
    "session_id",
    "turn_id",
    "seq",
    "role",
    "kind",
    "content_json",
    "native_id",
    "parent_native_id",
    "agent_path",
    "model",
    "created_at",
)
_MESSAGE_COLUMNS_RAW = (*_MESSAGE_COLUMNS_NO_RAW, "raw_json")


def _message_select_list(include_raw: bool, *, alias: str | None = None) -> str:
    """Column list for a `messages` SELECT, honoring `include_raw` (NFR-1)."""
    columns = _MESSAGE_COLUMNS_RAW if include_raw else _MESSAGE_COLUMNS_NO_RAW
    prefix = f"{alias}." if alias is not None else ""
    return ", ".join(f"{prefix}{column}" for column in columns)


class _StoreBackend(SQLiteBackend):  # type: ignore[misc,no-any-unimported]
    """yoyo's SQLite backend without its `_yoyo_log` rows.

    Each row holds `socket.getfqdn()`, a reverse DNS lookup that takes 35 s where no name server
    answers, and nothing reads them: `_MIGRATION_TABLE` records which migrations are applied and
    when.
    """

    def log_migration(self, _migration: object, _operation: str) -> None:
        return None


def _apply_file_migrations(db_path: str) -> None:
    """Apply the packaged migrations to a FILE-backed store through yoyo.

    Isolated in its own function purely for typing hygiene: yoyo ships no
    `py.typed` (pyproject's narrow `yoyo.*` override), so under
    `disallow_any_expr` every expression that touches it is `Any`. Keeping
    the `type: ignore[misc]`s here -- rather than relaxing the flag for the
    whole module, as the `tool_host`/`langchain_backend` overrides do --
    leaves the rest of this adapter, which does all the row mapping, fully
    strict.
    """
    # yoyo hands the path on inside a `file:` URI, where an unquoted `#`, `?` or `%20` names
    # another file. What `yoyo.get_backend` does, with the class above.
    backend = _StoreBackend(
        parse_uri(f"sqlite:///{quote(db_path)}"),  # type: ignore[misc]
        _MIGRATION_TABLE,
    )
    backend.init_database()
    migrations = read_migrations(str(_MIGRATIONS_DIR))  # type: ignore[misc]
    with backend.lock():  # type: ignore[misc]
        backend.apply_migrations(backend.to_apply(migrations))  # type: ignore[misc]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _row_to_session_row(row: tuple[object, ...]) -> SessionRow:
    """Map a `_SESSION_COLUMNS`-ordered row tuple to a `SessionRow`."""
    native_meta_raw = cast("str | None", row[12])
    native_meta: dict[str, object] | None = None
    if native_meta_raw is not None:
        native_meta = cast("dict[str, object]", json.loads(native_meta_raw))
    return SessionRow(
        session_id=cast(str, row[0]),
        backend=cast(BackendName, row[1]),
        profile=cast(str, row[2]),
        options_snapshot=cast("dict[str, object]", json.loads(cast(str, row[10]))),
        native_session_id=cast("str | None", row[3]),
        parent_session_id=cast("str | None", row[4]),
        spawn_kind=cast("SpawnKind | None", row[5]),
        spawned_by_message_id=cast("int | None", row[6]),
        title=cast("str | None", row[7]),
        cwd=cast("str | None", row[8]),
        system_prompt=cast("str | None", row[9]),
        status=cast(str, row[11]),
        native_meta=native_meta,
        native_history=cast("list[dict[str, object]]", json.loads(cast(str, row[13]))),
    )


def _row_to_stored_message(row: tuple[object, ...], *, include_raw: bool) -> StoredMessage:
    """Map a `_MESSAGE_COLUMNS_(NO_RAW|RAW)`-ordered row tuple to a
    `StoredMessage`. `raw` is `None` whenever `include_raw` is False,
    matching that the SELECT never fetched `raw_json` in that case."""
    raw: dict[str, object] | None = None
    if include_raw:
        raw_json = cast("str | None", row[11])
        if raw_json is not None:
            raw = cast("dict[str, object]", json.loads(raw_json))
    created_at = cast("str | None", row[10])
    return StoredMessage(
        role=cast(Role, row[3]),
        kind=cast(Kind, row[4]),
        content=cast("dict[str, object]", json.loads(cast(str, row[5]))),
        native_id=cast("str | None", row[6]),
        parent_native_id=cast("str | None", row[7]),
        agent_path=cast("str | None", row[8]),
        model=cast("str | None", row[9]),
        raw=raw,
        seq=cast(int, row[2]),
        session_id=cast(str, row[0]),
        turn_id=cast("str | None", row[1]),
        created_at=created_at if created_at is not None else "",
    )


class SqliteSessionStore(SessionStorePort):
    """`SessionStorePort` backed by a single SQLite file."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        # An in-memory database is PRIVATE TO ITS CONNECTION (verified:
        # two `:memory:` connections are two separate databases), so yoyo
        # -- which opens its own -- cannot migrate this store. See
        # `migrate()`.
        self._is_memory = self._db_path == _MEMORY_PATH
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._lock = threading.Lock()

    def migrate(self) -> None:
        """Apply this adapter's own migrations (`migrations/sqlite/`).

        Tradewind owns its schema; the caller supplies only the repository
        (this file, or `:memory:`). Idempotent.

        File-backed stores go through yoyo, which records per-migration
        bookkeeping in `_tradewind_yoyo_migrations` and takes its own lock.
        An in-memory store applies THE SAME `.sql` files directly through
        this connection instead: yoyo opens its own connection, and an
        in-memory database is private to its connection, so yoyo would
        migrate a throwaway database while this store saw nothing. That is
        also principled -- migrations exist to evolve a *persistent* store
        across versions, and an ephemeral database is created at the
        current schema and destroyed. Both paths read the same files, so
        they cannot drift.

        Failure modes:
            ConfigError: the store's `content_shape_version` (FR-5.9) is
                not the version this tradewind writes -- newer (a later
                tradewind wrote it) or older (no shape-migration registry
                exists yet). Never silently proceeds: reading one shape
                version as another corrupts the mirror's meaning.
        """
        with self._lock:
            if self._is_memory:
                for path in self._forward_migration_files():
                    self._conn.executescript(path.read_text(encoding="utf-8"))
                self._conn.commit()
            else:
                _apply_file_migrations(self._db_path)
            self._check_content_shape_version()

    @staticmethod
    def _forward_migration_files() -> list[Path]:
        """The forward `.sql` files in apply order (rollbacks excluded)."""
        return sorted(
            path
            for path in _MIGRATIONS_DIR.glob("[0-9]*.sql")
            if not path.name.endswith(".rollback.sql")
        )

    def _check_content_shape_version(self) -> None:
        """Guard the OTHER version axis (FR-5.9): the JSON shapes inside
        `messages.content_json`, which no DDL migration describes. Both
        directions are loud -- an older store needs a shape migration that
        does not exist yet, and pretending otherwise would read v1 shapes
        as if they were v2."""
        shape_row = cast(
            "tuple[object, ...] | None",
            self._conn.execute(
                "SELECT value FROM meta WHERE key = 'content_shape_version'"
            ).fetchone(),
        )
        if shape_row is None:
            return
        recorded = int(cast(str, shape_row[0]))
        if recorded > CONTENT_SHAPE_VERSION:
            raise ConfigError(
                f"store content_shape_version={recorded} is newer than this "
                f"tradewind's supported version {CONTENT_SHAPE_VERSION}; upgrade "
                "tradewind before opening this store"
            )
        if recorded < CONTENT_SHAPE_VERSION:
            raise ConfigError(
                f"store content_shape_version={recorded} predates this tradewind's "
                f"version {CONTENT_SHAPE_VERSION} and no shape migration exists for it; "
                "this store cannot be opened safely"
            )

    def _select_session_row(self, session_id: str) -> SessionRow | None:
        cur = self._conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE session_id = ?",
            (session_id,),
        )
        row = cast("tuple[object, ...] | None", cur.fetchone())
        if row is None:
            return None
        return _row_to_session_row(row)

    def _insert_session(self, row: SessionRow) -> None:
        options_snapshot = cast("dict[str, object]", row.options_snapshot)
        native_meta = cast("dict[str, object] | None", row.native_meta)
        native_history = cast("list[dict[str, object]]", row.native_history)
        now = _now_iso()
        self._conn.execute(
            f"INSERT INTO sessions ({_SESSION_COLUMNS}, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.session_id,
                row.backend,
                row.profile,
                row.native_session_id,
                row.parent_session_id,
                row.spawn_kind,
                row.spawned_by_message_id,
                row.title,
                row.cwd,
                row.system_prompt,
                json.dumps(options_snapshot),
                row.status,
                json.dumps(native_meta) if native_meta is not None else None,
                json.dumps(native_history),
                now,
                now,
            ),
        )

    def create_session(self, row: SessionRow) -> SessionRow:
        with self._lock:
            if self._select_session_row(row.session_id) is not None:
                raise SessionExists(row.session_id)
            self._insert_session(row)
            self._conn.commit()
        return row

    def get_session(self, session_id: str) -> SessionRow | None:
        with self._lock:
            return self._select_session_row(session_id)

    def ensure_session(self, row: SessionRow) -> SessionRow:
        with self._lock:
            existing = self._select_session_row(row.session_id)
            if existing is not None:
                return existing
            self._insert_session(row)
            self._conn.commit()
        return row

    def update_options(self, session_id: str, snapshot: dict[str, object]) -> None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE sessions SET options_json = ?, updated_at = ? WHERE session_id = ?",
                (json.dumps(snapshot), _now_iso(), session_id),
            )
            if cur.rowcount == 0:
                self._conn.rollback()
                raise SessionNotFound(session_id)
            self._conn.commit()

    def rehome_native(
        self,
        session_id: str,
        backend: BackendName,
        native_session_id: str | None,
    ) -> None:
        with self._lock:
            existing = self._select_session_row(session_id)
            if existing is None:
                raise SessionNotFound(session_id)
            history = [
                *cast("list[dict[str, object]]", existing.native_history),
                {"backend": existing.backend, "native_session_id": existing.native_session_id},
            ]
            # The meta belongs to the native session: another id starts it empty.
            meta = cast("dict[str, object] | None", existing.native_meta)
            if existing.native_session_id != native_session_id:
                meta = None
            self._conn.execute(
                "UPDATE sessions SET backend = ?, native_session_id = ?, "
                "native_history_json = ?, native_meta_json = ?, updated_at = ? "
                "WHERE session_id = ?",
                (
                    backend,
                    native_session_id,
                    json.dumps(history),
                    json.dumps(meta) if meta is not None else None,
                    _now_iso(),
                    session_id,
                ),
            )
            self._conn.commit()

    def set_native_meta(self, session_id: str, meta: dict[str, object] | None) -> None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE sessions SET native_meta_json = ?, updated_at = ? WHERE session_id = ?",
                (json.dumps(meta) if meta is not None else None, _now_iso(), session_id),
            )
            if cur.rowcount == 0:
                self._conn.rollback()
                raise SessionNotFound(session_id)
            self._conn.commit()

    def begin_turn(self, session_id: str, turn_id: str, native_turn_id: str | None) -> None:
        with self._lock:
            if self._select_session_row(session_id) is None:
                raise SessionNotFound(session_id)
            cur = self._conn.execute(
                "SELECT 1 FROM turns WHERE session_id = ? AND status = 'in_progress' LIMIT 1",
                (session_id,),
            )
            in_progress_row = cast("tuple[object, ...] | None", cur.fetchone())
            if in_progress_row is not None:
                raise TurnInProgress(session_id)
            cur = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM turns WHERE session_id = ?",
                (session_id,),
            )
            max_seq_row = cast("tuple[object, ...]", cur.fetchone())
            seq = cast(int, max_seq_row[0]) + 1
            self._conn.execute(
                "INSERT INTO turns (turn_id, session_id, native_turn_id, seq, status, started_at) "
                "VALUES (?, ?, ?, ?, 'in_progress', ?)",
                (turn_id, session_id, native_turn_id, seq, _now_iso()),
            )
            self._conn.commit()

    def append_message(self, session_id: str, turn_id: str | None, msg: NormalizedMessage) -> int:
        with self._lock:
            if turn_id is not None:
                cur = self._conn.execute(
                    "SELECT session_id FROM turns WHERE turn_id = ?", (turn_id,)
                )
                owner_row = cast("tuple[object, ...] | None", cur.fetchone())
                if owner_row is not None and owner_row[0] != session_id:
                    raise ValueError(
                        f"turn {turn_id!r} belongs to session {owner_row[0]!r}, not {session_id!r}"
                    )
            cur = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM messages WHERE session_id = ?",
                (session_id,),
            )
            max_seq_row = cast("tuple[object, ...]", cur.fetchone())
            seq = cast(int, max_seq_row[0]) + 1
            content = cast("dict[str, object]", msg.content)
            raw = cast("dict[str, object] | None", msg.raw)
            self._conn.execute(
                "INSERT INTO messages (session_id, turn_id, seq, role, kind, content_json, "
                "native_id, parent_native_id, agent_path, model, created_at, raw_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    turn_id,
                    seq,
                    msg.role,
                    msg.kind,
                    json.dumps(content),
                    msg.native_id,
                    msg.parent_native_id,
                    msg.agent_path,
                    msg.model,
                    _now_iso(),
                    json.dumps(raw) if raw is not None else None,
                ),
            )
            self._conn.commit()
            return seq

    def finalize_turn(
        self,
        turn_id: str,
        *,
        status: TurnStatus,
        final_text: str | None,
        usage: dict[str, object] | None,
        cost_usd: float | None,
        error: str | None,
        structured_output: dict[str, object] | None = None,
    ) -> None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE turns SET status = ?, final_text = ?, usage_json = ?, cost_usd = ?, "
                "completed_at = ?, error_json = ?, structured_output_json = ? WHERE turn_id = ?",
                (
                    status,
                    final_text,
                    json.dumps(usage) if usage is not None else None,
                    cost_usd,
                    _now_iso(),
                    json.dumps(error) if error is not None else None,
                    json.dumps(structured_output) if structured_output is not None else None,
                    turn_id,
                ),
            )
            if cur.rowcount == 0:
                self._conn.rollback()
                raise ValueError(f"unknown turn_id: {turn_id!r}")
            self._conn.commit()

    def turn_usages(self, session_id: str) -> list[TurnUsage]:
        with self._lock:
            rows = cast(
                "list[tuple[object, ...]]",
                self._conn.execute(
                    "SELECT turn_id, status, usage_json, cost_usd FROM turns "
                    "WHERE session_id = ? ORDER BY seq",
                    (session_id,),
                ).fetchall(),
            )
        usages: list[TurnUsage] = []
        for turn_id, status, usage_json, cost_usd in rows:
            decoded = (
                cast("dict[str, object]", json.loads(cast(str, usage_json)))
                if usage_json is not None
                else {}
            )
            usages.append(
                TurnUsage(
                    turn_id=cast(str, turn_id),
                    status=cast(TurnStatus, status),
                    usage={k: v for k, v in decoded.items() if isinstance(v, int)},
                    cost_usd=cast("float | None", cost_usd),
                )
            )
        return usages

    def sweep_stale_turns(self, session_id: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE turns SET status = 'failed', completed_at = ?, error_json = ? "
                "WHERE session_id = ? AND status = 'in_progress'",
                (
                    _now_iso(),
                    json.dumps("swept: turn was in_progress at store startup"),
                    session_id,
                ),
            )
            count = cur.rowcount
            self._conn.commit()
            return count

    def history(
        self,
        session_id: str,
        *,
        include_children: bool = False,
        include_raw: bool = False,
        after_seq: int | None = None,
        limit: int | None = None,
    ) -> list[StoredMessage]:
        with self._lock:
            if include_children:
                # Recursive CTE over sessions.parent_session_id, joined to
                # messages, ordered (session_id, seq) (ARCHITECTURE §4.2).
                # after_seq/limit are flat-mode-only for now (task-5 brief).
                columns = _message_select_list(include_raw, alias="m")
                sql = (
                    "WITH RECURSIVE descendants(session_id) AS ("
                    "SELECT ? "
                    "UNION ALL "
                    "SELECT s.session_id FROM sessions s "
                    "JOIN descendants d ON s.parent_session_id = d.session_id"
                    ") "
                    f"SELECT {columns} FROM descendants d "
                    "JOIN messages m ON m.session_id = d.session_id "
                    "ORDER BY m.session_id, m.seq"
                )
                cur = self._conn.execute(sql, (session_id,))
            else:
                columns = _message_select_list(include_raw)
                sql = f"SELECT {columns} FROM messages WHERE session_id = ?"
                params: list[object] = [session_id]
                if after_seq is not None:
                    sql += " AND seq > ?"
                    params.append(after_seq)
                sql += " ORDER BY seq"
                if limit is not None:
                    sql += " LIMIT ?"
                    params.append(limit)
                cur = self._conn.execute(sql, tuple(params))
            rows = cast("list[tuple[object, ...]]", cur.fetchall())
        return [_row_to_stored_message(row, include_raw=include_raw) for row in rows]

    def copy_history(
        self, src_session_id: str, dst_row: SessionRow, up_to_seq: int | None = None
    ) -> SessionRow:
        with self._lock:
            if self._select_session_row(src_session_id) is None:
                raise SessionNotFound(src_session_id)
            if self._select_session_row(dst_row.session_id) is not None:
                raise SessionExists(dst_row.session_id)
            # Fork lineage is forced regardless of what dst_row carries for
            # these two fields (task-5 brief).
            forked_row = replace(dst_row, spawn_kind="fork", parent_session_id=src_session_id)
            self._insert_session(forked_row)

            sql = (
                "SELECT role, kind, content_json, native_id, parent_native_id, "
                "agent_path, model, created_at, raw_json FROM messages WHERE session_id = ?"
            )
            params: list[object] = [src_session_id]
            if up_to_seq is not None:
                sql += " AND seq <= ?"
                params.append(up_to_seq)
            sql += " ORDER BY seq"
            cur = self._conn.execute(sql, tuple(params))
            rows = cast("list[tuple[object, ...]]", cur.fetchall())

            for new_seq, row in enumerate(rows, start=1):
                self._conn.execute(
                    "INSERT INTO messages (session_id, turn_id, seq, role, kind, content_json, "
                    "native_id, parent_native_id, agent_path, model, created_at, raw_json) "
                    "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (dst_row.session_id, new_seq, *row),
                )
            self._conn.commit()
        return forked_row

    def import_native_items(
        self, session_id: str, turn_id: str | None, items: list[NormalizedMessage]
    ) -> int:
        with self._lock:
            if self._select_session_row(session_id) is None:
                raise SessionNotFound(session_id)
            cur = self._conn.execute(
                "SELECT native_id FROM messages WHERE session_id = ? AND native_id IS NOT NULL",
                (session_id,),
            )
            # Snapshot of native_ids already persisted *before* this call --
            # deliberately never mutated by the loop below (task-11 fix): a
            # single native transcript entry legitimately produces several
            # `items` sharing one `native_id` (`claude_backend.py`'s
            # `native_transcript_items`/`assistant_message_items` -- e.g. a
            # thinking block plus a tool_use block from one assistant turn),
            # and all of them must land, not just the first. Dedup here is
            # about not re-inserting a *previous call's* rows (idempotency
            # across repeated `reconcile()` calls), not about uniqueness of
            # `native_id` within one call.
            existing_native_ids = {
                cast(str, row[0]) for row in cast("list[tuple[object, ...]]", cur.fetchall())
            }
            cur = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM messages WHERE session_id = ?",
                (session_id,),
            )
            seq = cast(int, cast("tuple[object, ...]", cur.fetchone())[0])

            inserted = 0
            for item in items:
                if item.native_id is not None and item.native_id in existing_native_ids:
                    continue
                seq += 1
                content = cast("dict[str, object]", item.content)
                raw = cast("dict[str, object] | None", item.raw)
                self._conn.execute(
                    "INSERT INTO messages (session_id, turn_id, seq, role, kind, content_json, "
                    "native_id, parent_native_id, agent_path, model, created_at, raw_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        session_id,
                        turn_id,
                        seq,
                        item.role,
                        item.kind,
                        json.dumps(content),
                        item.native_id,
                        item.parent_native_id,
                        item.agent_path,
                        item.model,
                        _now_iso(),
                        json.dumps(raw) if raw is not None else None,
                    ),
                )
                inserted += 1
            self._conn.commit()
            return inserted

    def last_native_id(self, session_id: str) -> str | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT native_id FROM messages WHERE session_id = ? AND native_id IS NOT NULL "
                "ORDER BY seq DESC LIMIT 1",
                (session_id,),
            )
            row = cast("tuple[object, ...] | None", cur.fetchone())
        return cast(str, row[0]) if row is not None else None
