"""SQLite-backed persistent store for the memory MCP server.

Three tables are used:

- ``memories`` — the memory itself: title, optional text, optional file reference, metadata.
- ``tags`` — unique tags shared across memories.
- ``memory_tags`` — many-to-many relation between memories and tags.

Binary content is stored on disk next to the database as ``<sha256>.<extension>``;
the ``memories.filename`` column holds that file name. A memory may hold text,
a file, or both. Memories are soft-deleted: ``status`` is set to 1 and the row
is hidden from every query.

Schema changes are applied from versioned SQL files in the ``sql/`` directory
next to this module. The ``migrations`` table records which files have run,
keyed by their CRC32.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import threading
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_TITLE_CHARS = 500
MAX_TAG_CHARS = 100
MAX_TAGS = 100
MAX_PAGE_SIZE = 100

SQL_DIR = Path(__file__).parent / "sql"
_MIGRATION_NAME_RE = re.compile(r"^(\d+)[_-](.+\.sql)$")

_MIME_RE = re.compile(
    r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*(?:\s*;.*)?$"
)

_MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS migrations (
    crc32 INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
)
"""

_SUMMARY_COLUMNS = """
    m.id,
    m.title,
    m.created_at,
    m.updated_at,
    CASE WHEN m.filename IS NULL THEN 0 ELSE 1 END AS has_binary,
    CASE WHEN m.text_content IS NULL THEN 0 ELSE length(m.text_content) END AS text_size,
    COALESCE((
        SELECT json_group_array(x.tag)
        FROM (
            SELECT t.tag AS tag
            FROM memory_tags mt
            JOIN tags t ON t.id = mt.tag_id
            WHERE mt.memory_id = m.id
            ORDER BY t.tag COLLATE NOCASE ASC
        ) AS x
    ), '[]') AS tags
"""

_ALL_COLUMNS = (
    "id, title, text_content, filename, mime_type, sha256, created_at, updated_at"
)


class MemoryStoreError(Exception):
    """Base class for store errors that are safe to show to the model."""


class MemoryValidationError(MemoryStoreError, ValueError):
    """Invalid input for a memory operation."""


class MemoryNotFoundError(MemoryStoreError, LookupError):
    """Raised when a memory id does not exist."""

    def __init__(self, memory_id: int):
        self.memory_id = memory_id
        super().__init__(f"Memory {memory_id} was not found.")


@dataclass(frozen=True)
class Memory:
    """A full memory row, including its content."""

    id: int
    title: str
    tags: list[str]
    text_content: str | None
    filename: str | None
    mime_type: str
    sha256: str
    created_at: str
    updated_at: str

    def summary(self) -> dict[str, Any]:
        """Return compact metadata (without file bytes) for tool responses."""
        return {
            "id": self.id,
            "title": self.title,
            "tags": list(self.tags),
            "has_binary": self.filename is not None,
            "text_size": len(self.text_content) if self.text_content is not None else 0,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _sql_literal(value: str) -> str:
    """Quote *value* as a SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


def utc_now() -> str:
    """Return the current UTC time as an ISO-8601 string (lexicographically sortable)."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clean_title(title: str) -> str:
    if not isinstance(title, str):
        raise MemoryValidationError("title must be a string")
    cleaned = " ".join(title.split())
    if not cleaned:
        raise MemoryValidationError("title must not be empty")
    if len(cleaned) > MAX_TITLE_CHARS:
        raise MemoryValidationError(
            f"title is too long ({len(cleaned)} characters); maximum is {MAX_TITLE_CHARS}"
        )
    return cleaned


def _clean_text(text: str) -> str:
    if not isinstance(text, str):
        raise MemoryValidationError("text must be a string")
    if not text.strip():
        raise MemoryValidationError("text content must not be empty")
    return text


def clean_mime_type(mime_type: str | None) -> str:
    """Validate and normalize a MIME type."""
    if mime_type is None:
        raise MemoryValidationError("mime_type is required")
    if not isinstance(mime_type, str):
        raise MemoryValidationError("mime_type must be a string")
    cleaned = mime_type.strip().lower()
    if not cleaned:
        raise MemoryValidationError("mime_type must not be empty")
    if not _MIME_RE.match(cleaned):
        raise MemoryValidationError(
            f"mime_type {mime_type!r} is not a valid MIME type "
            "(expected e.g. 'image/png' or 'application/pdf')"
        )
    return cleaned


def _resolve_mime_type(mime_type: str | None, *, has_file: bool) -> str:
    """Resolve the MIME type: required for file memories, defaulted for text ones."""
    if mime_type is not None:
        return clean_mime_type(mime_type)
    if has_file:
        raise MemoryValidationError("mime_type is required when file content is provided")
    return "text/plain"


def extension_for_mime_type(mime_type: str) -> str:
    """Return a file extension (including leading dot) for *mime_type*."""
    essence = clean_mime_type(mime_type).split(";", 1)[0].strip()
    guessed = mimetypes.guess_extension(essence)
    return guessed or ".bin"


def _clean_file_bytes(data: bytes) -> bytes:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise MemoryValidationError("file content must be bytes")
    cleaned = bytes(data)
    if not cleaned:
        raise MemoryValidationError("file content must not be empty")
    return cleaned


def _hash_text(text: str | None, file_sha: str | None) -> str:
    digest = hashlib.sha256()
    if text is not None:
        digest.update(text.encode("utf-8"))
    if file_sha is not None:
        digest.update(file_sha.encode("ascii"))
    return digest.hexdigest()


def normalize_tags(tags: list[str] | tuple[str, ...] | str | None) -> list[str] | None:
    """Normalize tags from a list, comma/semicolon-separated string, or JSON array string.

    Returns None only when the input is None, so callers can distinguish
    "not provided" from an explicitly empty list.
    """
    if tags is None:
        return None
    if isinstance(tags, str):
        raw = tags.strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise MemoryValidationError(
                    "tags string looks like a JSON array but could not be parsed"
                ) from exc
            values: list[Any] = parsed
        else:
            values = [part for part in re.split(r"[,;\n]+", raw)]
    elif isinstance(tags, (list, tuple)):
        values = list(tags)
    else:
        raise MemoryValidationError("tags must be a list of strings or a comma-separated string")

    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise MemoryValidationError("each tag must be a string")
        tag = " ".join(value.strip().lstrip("#").split())
        if not tag:
            continue
        if len(tag) > MAX_TAG_CHARS:
            raise MemoryValidationError(
                f"tag {tag[:40]!r} is too long; maximum is {MAX_TAG_CHARS} characters"
            )
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(tag)
        if len(result) > MAX_TAGS:
            raise MemoryValidationError(f"too many tags; maximum is {MAX_TAGS}")
    return result


def decode_base64(value: str) -> bytes:
    """Decode a base64 string into bytes, tolerating whitespace and missing padding."""
    if not isinstance(value, str) or not value.strip():
        raise MemoryValidationError("file content must be a non-empty base64 string")
    compact = "".join(value.split())
    compact += "=" * (-len(compact) % 4)
    try:
        data = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MemoryValidationError("file content is not valid base64") from exc
    return data


def _clean_phrases(phrases: list[str] | tuple[str, ...] | str | None) -> list[str]:
    """Normalize search phrases: strip whitespace, drop empties, deduplicate."""
    if phrases is None:
        return []
    if isinstance(phrases, str):
        values: list[Any] = [phrases]
    elif isinstance(phrases, (list, tuple)):
        values = list(phrases)
    else:
        raise MemoryValidationError("phrases must be a list of strings")
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise MemoryValidationError("each phrase must be a string")
        phrase = " ".join(value.split())
        if not phrase:
            continue
        key = phrase.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(phrase)
    return result


def _like_pattern(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _load_tags(conn: sqlite3.Connection, memory_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT t.tag AS tag FROM memory_tags mt JOIN tags t ON t.id = mt.tag_id "
        "WHERE mt.memory_id = ? ORDER BY t.tag COLLATE NOCASE ASC",
        (memory_id,),
    ).fetchall()
    return [row["tag"] for row in rows]


def _resolve_tag_ids(conn: sqlite3.Connection, tags: list[str]) -> list[int]:
    """Return ids for *tags*, inserting any that do not exist yet.

    The ``tags.tag`` column is ``UNIQUE COLLATE NOCASE``, so lookups are
    case-insensitive and reuse an existing row's original spelling.
    """
    ids: list[int] = []
    for tag in tags:
        row = conn.execute("SELECT id FROM tags WHERE tag = ?", (tag,)).fetchone()
        if row is None:
            cur = conn.execute("INSERT INTO tags (tag) VALUES (?)", (tag,))
            assert cur.lastrowid is not None
            ids.append(int(cur.lastrowid))
        else:
            ids.append(int(row["id"]))
    return ids


def _set_memory_tags(conn: sqlite3.Connection, memory_id: int, tags: list[str]) -> None:
    conn.execute("DELETE FROM memory_tags WHERE memory_id = ?", (memory_id,))
    for tag_id in _resolve_tag_ids(conn, tags):
        conn.execute(
            "INSERT OR IGNORE INTO memory_tags (memory_id, tag_id) VALUES (?, ?)",
            (memory_id, tag_id),
        )


def _row_to_memory(row: sqlite3.Row, tags: list[str]) -> Memory:
    return Memory(
        id=int(row["id"]),
        title=row["title"],
        tags=tags,
        text_content=row["text_content"],
        filename=row["filename"],
        mime_type=row["mime_type"],
        sha256=row["sha256"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _summary_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "title": row["title"],
        "tags": json.loads(row["tags"]) if row["tags"] else [],
        "has_binary": bool(row["has_binary"]),
        "text_size": int(row["text_size"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class MemoryStore:
    """Thread-safe SQLite store; a new connection is opened per operation."""

    def __init__(
        self,
        db_path: str | Path,
        files_dir: str | Path | None = None,
        sql_dir: str | Path | None = None,
    ):
        self.db_path = Path(db_path).expanduser()
        self.files_dir = (
            Path(files_dir).expanduser()
            if files_dir is not None
            else self.db_path.parent / f"{self.db_path.stem}_files"
        )
        self.sql_dir = Path(sql_dir).expanduser() if sql_dir is not None else SQL_DIR
        self._init_lock = threading.Lock()
        self._initialized = False
        self._ensure_initialized()

    # ------------------------------------------------------------------ setup

    def _ensure_initialized(self) -> None:
        with self._init_lock:
            if self._initialized:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
            try:
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA busy_timeout = 10000")
                conn.execute("PRAGMA journal_mode = WAL")
                self._migrate(conn)
            finally:
                conn.close()
            self._initialized = True

    @staticmethod
    def _discover_migrations(sql_dir: Path = SQL_DIR) -> list[tuple[int, str, str, Path]]:
        """Return ``(crc32, name, sql, path)`` for every migration, ordered by prefix."""
        found: list[tuple[int, int, str, str, Path]] = []
        for path in sql_dir.glob("*.sql"):
            match = _MIGRATION_NAME_RE.match(path.name)
            if match is None:
                raise MemoryStoreError(
                    f"Migration file {path.name!r} does not follow the naming pattern "
                    "'<version>_<name>.sql'."
                )
            order = int(match.group(1))
            sql = path.read_text(encoding="utf-8").strip() or "-- empty migration"
            crc32 = zlib.crc32(sql.encode("utf-8"))
            found.append((order, crc32, path.name, sql, path))
        found.sort(key=lambda item: (item[0], item[2]))
        return [(crc32, name, sql, path) for _, crc32, name, sql, path in found]

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Apply pending SQL migrations and verify applied ones are unchanged."""
        conn.executescript(_MIGRATIONS_TABLE_SQL)
        applied = {
            row[0]: int(row[1])
            for row in conn.execute("SELECT name, crc32 FROM migrations").fetchall()
        }
        discovered = self._discover_migrations(self.sql_dir)
        by_name = {name: crc32 for crc32, name, _sql, _path in discovered}
        # Verify recorded migrations are intact.
        for name, crc32 in applied.items():
            if name not in by_name:
                raise MemoryStoreError(
                    f"Applied migration {name!r} is missing from {str(self.sql_dir)!r}."
                )
            if by_name[name] != crc32:
                raise MemoryStoreError(
                    f"Migration {name!r} was modified after being applied; "
                    "add a new migration instead."
                )
        # Apply each pending SQL file in its own transaction and record its crc32.
        for crc32, name, sql, _path in discovered:
            if name in applied:
                continue
            script = "\n".join(
                [
                    "BEGIN IMMEDIATE;",
                    sql,
                    "INSERT INTO migrations (crc32, name, applied_at) VALUES "
                    f"({crc32}, {_sql_literal(name)}, {_sql_literal(utc_now())});",
                    "COMMIT;",
                ]
            )
            try:
                conn.executescript(script)
            except sqlite3.Error as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise MemoryStoreError(
                    f"Migration {name} (crc32 {crc32}) failed: {exc}"
                ) from exc

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self._ensure_initialized()
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 10000")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")
        except BaseException:
            if write:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    def _write_file(self, data: bytes, mime_type: str) -> tuple[str, str]:
        """Write *data* to the files dir; return ``(filename, sha256)``."""
        digest = hashlib.sha256(data).hexdigest()
        extension = extension_for_mime_type(mime_type)
        name = f"{digest}{extension}"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        target = self.files_dir / name
        if not target.exists():
            tmp = self.files_dir / f".{name}.{threading.get_ident()}.tmp"
            tmp.write_bytes(data)
            os.replace(tmp, target)
        return name, digest

    def read_file(self, filename: str) -> bytes:
        """Read a stored file by its on-disk name."""
        path = self.files_dir / filename
        try:
            return path.read_bytes()
        except FileNotFoundError as exc:
            raise MemoryStoreError(f"Stored file {filename!r} is missing.") from exc

    # ------------------------------------------------------------------- CRUD

    def add(
        self,
        *,
        title: str,
        text: str | None = None,
        filename: bytes | None = None,
        mime_type: str | None = None,
        tags: list[str] | str | None = None,
    ) -> Memory:
        """Create a memory. Provide text, file bytes, or both."""
        clean_title = _clean_title(title)
        if text is None and filename is None:
            raise MemoryValidationError("Provide at least one of 'text' or 'filename'.")
        clean_mime = _resolve_mime_type(mime_type, has_file=filename is not None)
        clean_text = _clean_text(text) if text is not None else None
        clean_file = _clean_file_bytes(filename) if filename is not None else None
        clean_tags = normalize_tags(tags) or []

        stored_name: str | None = None
        file_sha: str | None = None
        if clean_file is not None:
            stored_name, file_sha = self._write_file(clean_file, clean_mime)
        digest = _hash_text(clean_text, file_sha)
        now = utc_now()

        with self._connect(write=True) as conn:
            cur = conn.execute(
                "INSERT INTO memories "
                "(title, text_content, filename, mime_type, sha256, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    clean_title,
                    clean_text,
                    stored_name,
                    clean_mime,
                    digest,
                    now,
                    now,
                ),
            )
            memory_id = cur.lastrowid
            assert memory_id is not None
            _set_memory_tags(conn, memory_id, clean_tags)

        return Memory(
            id=memory_id,
            title=clean_title,
            tags=sorted(clean_tags, key=str.casefold),
            text_content=clean_text,
            filename=stored_name,
            mime_type=clean_mime,
            sha256=digest,
            created_at=now,
            updated_at=now,
        )

    def get(self, memory_id: int) -> Memory:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_ALL_COLUMNS} FROM memories WHERE id = ? AND status = 0",
                (memory_id,),
            ).fetchone()
            if row is None:
                raise MemoryNotFoundError(memory_id)
            tags = _load_tags(conn, memory_id)
        return _row_to_memory(row, tags)

    def forget(self, memory_id: int) -> Memory:
        """Mark a memory as forgotten; it stays in the database but is hidden everywhere."""
        with self._connect(write=True) as conn:
            row = conn.execute(
                f"SELECT {_ALL_COLUMNS} FROM memories WHERE id = ? AND status = 0",
                (memory_id,),
            ).fetchone()
            if row is None:
                raise MemoryNotFoundError(memory_id)
            record = _row_to_memory(row, _load_tags(conn, memory_id))
            conn.execute("UPDATE memories SET status = 1 WHERE id = ?", (memory_id,))
        return record

    # ---------------------------------------------------------------- queries

    def _filter_sql(
        self,
        *,
        tags: list[str] | tuple[str, ...] | str | None,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = ["m.status = 0"]
        params: list[Any] = []
        clean_tags = normalize_tags(tags) if tags is not None else []
        if clean_tags:
            tag_clauses = []
            for tag in clean_tags:
                tag_clauses.append(
                    "EXISTS (SELECT 1 FROM memory_tags mt JOIN tags t ON t.id = mt.tag_id "
                    "WHERE mt.memory_id = m.id AND t.tag = ?)"
                )
                params.append(tag)
            clauses.append("(" + " AND ".join(tag_clauses) + ")")
        return clauses, params

    @staticmethod
    def _validate_paging(limit: int, offset: int) -> None:
        if not isinstance(limit, int) or limit < 1 or limit > MAX_PAGE_SIZE:
            raise MemoryValidationError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
        if not isinstance(offset, int) or offset < 0:
            raise MemoryValidationError("offset must be zero or greater")

    def list_memories(
        self,
        *,
        tags: list[str] | tuple[str, ...] | str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._validate_paging(limit, offset)
        clauses, params = self._filter_sql(tags=tags)
        where_sql = " WHERE " + " AND ".join(clauses)
        count_sql = f"SELECT COUNT(*) AS total FROM memories AS m{where_sql}"
        select_sql = (
            f"SELECT {_SUMMARY_COLUMNS} FROM memories AS m{where_sql} "
            "ORDER BY m.updated_at DESC, m.id DESC LIMIT ? OFFSET ?"
        )
        with self._connect() as conn:
            total = conn.execute(count_sql, params).fetchone()["total"]
            rows = conn.execute(select_sql, [*params, limit, offset]).fetchall()
        items = [_summary_from_row(row) for row in rows]
        return {
            "total": int(total),
            "count": len(items),
            "limit": limit,
            "offset": offset,
            "memories": items,
        }

    def search_memories(
        self,
        *,
        phrases: list[str] | tuple[str, ...] | str,
        tags: list[str] | tuple[str, ...] | str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._validate_paging(limit, offset)
        clean_phrases = _clean_phrases(phrases)
        if not clean_phrases:
            raise MemoryValidationError(
                "phrases must contain at least one non-empty phrase; "
                "use list_memories to browse without searching"
            )

        clauses: list[str] = []
        params: list[Any] = []
        term_clauses: list[str] = []
        for phrase in clean_phrases:
            pattern = _like_pattern(phrase)
            term_clauses.append(
                "(m.title LIKE ? ESCAPE '\\' OR m.text_content LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern])
        clauses.append("(" + " AND ".join(term_clauses) + ")")

        filter_clauses, filter_params = self._filter_sql(tags=tags)
        clauses.extend(filter_clauses)
        params.extend(filter_params)
        where_sql = " WHERE " + " AND ".join(clauses)

        count_sql = f"SELECT COUNT(*) AS total FROM memories AS m{where_sql}"
        select_sql = (
            f"SELECT {_SUMMARY_COLUMNS} FROM memories AS m{where_sql} "
            "ORDER BY m.updated_at DESC, m.id DESC LIMIT ? OFFSET ?"
        )
        with self._connect() as conn:
            total = conn.execute(count_sql, params).fetchone()["total"]
            rows = conn.execute(select_sql, [*params, limit, offset]).fetchall()
        items = [_summary_from_row(row) for row in rows]
        return {
            "phrases": clean_phrases,
            "total": int(total),
            "count": len(items),
            "limit": limit,
            "offset": offset,
            "memories": items,
        }

    # ------------------------------------------------------------------ meta

    def list_tags(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT t.tag AS tag "
                "FROM memory_tags mt "
                "JOIN tags t ON t.id = mt.tag_id "
                "JOIN memories m ON m.id = mt.memory_id "
                "WHERE m.status = 0 "
                "ORDER BY lower(t.tag) ASC"
            ).fetchall()
        return {"tags": [row["tag"] for row in rows]}
