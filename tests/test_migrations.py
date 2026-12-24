"""Tests for SQL-file schema migrations."""

from __future__ import annotations

import sqlite3
import zlib

import pytest

from memory_mcp.storage import SQL_DIR, MemoryStore, MemoryStoreError


def _crc32(sql: str) -> int:
    """The migration crc32 column is the CRC32 hash of its SQL content."""
    return zlib.crc32(sql.encode("utf-8"))


def _sql_dir(tmp_path, files: dict[str, str]):
    sql_dir = tmp_path / "sql"
    sql_dir.mkdir()
    for name, content in files.items():
        (sql_dir / name).write_text(content, encoding="utf-8")
    return sql_dir


def test_initial_migration_is_applied_and_recorded(tmp_path):
    db = tmp_path / "db.sqlite3"
    store = MemoryStore(db)

    with store._connect() as conn:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert {"memories", "tags", "memory_tags", "migrations"} <= tables
        migrations = conn.execute(
            "SELECT crc32, name, applied_at FROM migrations ORDER BY crc32"
        ).fetchall()
        initial_sql = (SQL_DIR / "0001_initial.sql").read_text(encoding="utf-8").strip()
        assert [(m["crc32"], m["name"]) for m in migrations] == [
            (_crc32(initial_sql), "0001_initial.sql")
        ]
        assert migrations[0]["applied_at"]

    # The store works on the migrated schema.
    mem = store.add(title="T", text="hello")
    assert store.get(mem.id).title == "T"


def test_sql_files_live_in_sql_directory():
    files = sorted(p.name for p in SQL_DIR.glob("*.sql"))
    assert "0001_initial.sql" in files
    assert SQL_DIR.is_dir()


def test_pending_migrations_run_in_order_and_are_recorded(tmp_path):
    first_sql = "CREATE TABLE first_table (id INTEGER PRIMARY KEY);"
    second_sql = (
        "CREATE TABLE second_table (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO second_table (id) VALUES (42);"
    )
    third_sql = "CREATE INDEX idx_second ON second_table (id);"
    sql_dir = _sql_dir(
        tmp_path,
        {
            "0001_first.sql": first_sql,
            "0002_second.sql": second_sql,
            "0010_third.sql": third_sql,
        },
    )
    store = MemoryStore(tmp_path / "db.sqlite3", sql_dir=sql_dir)

    with store._connect() as conn:
        # Migrations ran by file prefix order: 0002 creates second_table before
        # 0010 indexes it (the crc32 column is the content hash, not the order).
        rows = conn.execute("SELECT crc32, name FROM migrations").fetchall()
        by_name = {row["name"]: row["crc32"] for row in rows}
        assert by_name == {
            "0001_first.sql": _crc32(first_sql),
            "0002_second.sql": _crc32(second_sql),
            "0010_third.sql": _crc32(third_sql),
        }
        assert conn.execute("SELECT id FROM second_table").fetchone()["id"] == 42
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert "idx_second" in indexes


def test_applied_migrations_are_not_run_again(tmp_path):
    sql_dir = _sql_dir(
        tmp_path,
        {"0001_first.sql": "CREATE TABLE first_table (id INTEGER PRIMARY KEY);"},
    )
    db = tmp_path / "db.sqlite3"
    MemoryStore(db, sql_dir=sql_dir)

    # A fresh store over the same DB must not re-run the migration; the
    # migration uses a plain CREATE TABLE, which would fail a second time.
    reopened = MemoryStore(db, sql_dir=sql_dir)
    with reopened._connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM migrations").fetchone()[0]
        assert count == 1


def test_failed_migration_rolls_back_and_is_not_recorded(tmp_path):
    good_sql = "CREATE TABLE good_table (id INTEGER PRIMARY KEY);"
    bad_sql = "CREATE TABLE partial_table (id INTEGER PRIMARY KEY);\nTHIS IS NOT SQL;"
    sql_dir = _sql_dir(
        tmp_path,
        {"0001_good.sql": good_sql, "0002_bad.sql": bad_sql},
    )
    db = tmp_path / "db.sqlite3"

    with pytest.raises(MemoryStoreError, match="0002_bad.sql"):
        MemoryStore(db, sql_dir=sql_dir)

    conn = sqlite3.connect(db)
    try:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE '%_table'"
            )
        }
        # The good migration committed; the failed one rolled back entirely.
        assert names == {"good_table"}
        assert conn.execute("SELECT COUNT(*) FROM migrations").fetchone()[0] == 1
        assert (
            conn.execute("SELECT crc32 FROM migrations").fetchone()[0] == _crc32(good_sql)
        )
    finally:
        conn.close()


def test_edited_migration_is_rejected(tmp_path):
    sql_dir = _sql_dir(
        tmp_path, {"0001_first.sql": "CREATE TABLE IF NOT EXISTS t1 (id INTEGER);"}
    )
    db = tmp_path / "db.sqlite3"
    MemoryStore(db, sql_dir=sql_dir)

    # Changing the SQL changes the CRC32; the migration is already applied, so
    # the store refuses to run the edited script again.
    (sql_dir / "0001_first.sql").write_text(
        "CREATE TABLE IF NOT EXISTS t1 (id INTEGER);\nCREATE TABLE IF NOT EXISTS t2 (id INTEGER);",
        encoding="utf-8",
    )
    with pytest.raises(MemoryStoreError, match="was modified after being applied"):
        MemoryStore(db, sql_dir=sql_dir)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM migrations").fetchone()[0] == 1
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "t2" not in tables


def test_missing_applied_migration_file_is_rejected(tmp_path):
    sql_dir = _sql_dir(
        tmp_path, {"0001_first.sql": "CREATE TABLE IF NOT EXISTS t1 (id INTEGER);"}
    )
    db = tmp_path / "db.sqlite3"
    MemoryStore(db, sql_dir=sql_dir)

    (sql_dir / "0001_first.sql").unlink()
    with pytest.raises(MemoryStoreError, match="is missing from"):
        MemoryStore(db, sql_dir=sql_dir)


def test_duplicate_crc32_rolls_back_the_second_migration(tmp_path):
    # Identical SQL gives the same crc32; the second insert hits the primary key
    # and the whole second migration is rolled back.
    same_sql = "CREATE TABLE IF NOT EXISTS t (id INTEGER);"
    sql_dir = _sql_dir(
        tmp_path, {"0001_a.sql": same_sql, "0002_b.sql": same_sql}
    )
    db = tmp_path / "db.sqlite3"

    with pytest.raises(MemoryStoreError, match="UNIQUE constraint failed"):
        MemoryStore(db, sql_dir=sql_dir)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM migrations").fetchone()[0] == 1


def test_migration_that_closes_transaction_before_failing(tmp_path):
    # The script rolls back its own transaction before the bad statement, so
    # conn.in_transaction is already False when the error is raised.
    sql_dir = _sql_dir(
        tmp_path, {"0001_selfrollback.sql": "ROLLBACK;\nTHIS IS NOT SQL;"}
    )
    db = tmp_path / "db.sqlite3"
    with pytest.raises(MemoryStoreError, match="0001_selfrollback.sql"):
        MemoryStore(db, sql_dir=sql_dir)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM migrations").fetchone()[0] == 0


def test_bad_migration_filename_is_rejected(tmp_path):
    sql_dir = _sql_dir(tmp_path, {"not_numbered.sql": "SELECT 1;"})
    with pytest.raises(MemoryStoreError, match="naming pattern"):
        MemoryStore(tmp_path / "db.sqlite3", sql_dir=sql_dir)
