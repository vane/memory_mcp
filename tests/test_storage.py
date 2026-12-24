"""Unit tests for the SQLite storage layer."""

from __future__ import annotations

import base64
import hashlib

import pytest

from memory_mcp.storage import (
    MemoryNotFoundError,
    MemoryStore,
    MemoryStoreError,
    MemoryValidationError,
    _clean_phrases,
    clean_mime_type,
    decode_base64,
    extension_for_mime_type,
    normalize_tags,
)


@pytest.fixture()
def store(tmp_path):
    return MemoryStore(tmp_path / "memories.sqlite3")


# --------------------------------------------------------------------- tags/payload helpers


def test_normalize_tags_accepts_lists_strings_and_json():
    assert normalize_tags(["  #Ops ", "deploy"]) == ["Ops", "deploy"]
    assert normalize_tags("a, b; c\n") == ["a", "b", "c"]
    assert normalize_tags('["x", "y"]') == ["x", "y"]
    assert normalize_tags(["ops", "OPS", "ops"]) == ["ops"]
    assert normalize_tags("") == []
    assert normalize_tags(None) is None


def test_normalize_tags_rejects_bad_json_and_long_tags():
    with pytest.raises(MemoryValidationError, match="JSON array"):
        normalize_tags("[not json")
    with pytest.raises(MemoryValidationError, match="too long"):
        normalize_tags(["x" * 101])
    with pytest.raises(MemoryValidationError, match="each tag"):
        normalize_tags([1])  # type: ignore[list-item]


def test_decode_base64_handles_padding_and_whitespace():
    assert decode_base64(base64.b64encode(b"hello").decode()) == b"hello"
    assert decode_base64("aGVsbG8") == b"hello"  # missing padding
    assert decode_base64("aGVs bG8=\n") == b"hello"  # embedded whitespace


def test_decode_base64_rejects_invalid_input():
    with pytest.raises(MemoryValidationError, match="base64"):
        decode_base64("!!!not base64!!!")
    with pytest.raises(MemoryValidationError, match="non-empty"):
        decode_base64("")


def test_clean_mime_type_validates_input():
    assert clean_mime_type(" IMAGE/PNG ") == "image/png"
    with pytest.raises(MemoryValidationError, match="mime_type is required"):
        clean_mime_type(None)
    with pytest.raises(MemoryValidationError, match="must be a string"):
        clean_mime_type(123)  # type: ignore[arg-type]
    with pytest.raises(MemoryValidationError, match="must not be empty"):
        clean_mime_type("   ")


def test_clean_phrases_validates_input():
    assert _clean_phrases(None) == []
    assert _clean_phrases("  a b  ") == ["a b"]
    with pytest.raises(MemoryValidationError, match="phrases must be a list"):
        _clean_phrases(123)  # type: ignore[arg-type]
    with pytest.raises(MemoryValidationError, match="each phrase"):
        _clean_phrases(["a", 1])  # type: ignore[list-item]


def test_normalize_tags_rejects_invalid_type_and_skips_empty():
    assert normalize_tags(["", "  ", "ok"]) == ["ok"]
    with pytest.raises(MemoryValidationError, match="must be a list of strings"):
        normalize_tags(123)  # type: ignore[arg-type]
    with pytest.raises(MemoryValidationError, match="too many tags"):
        normalize_tags([f"t{i}" for i in range(101)])


def test_extension_for_mime_type():
    assert extension_for_mime_type("image/png") == ".png"
    assert extension_for_mime_type("audio/mpeg") == ".mp3"
    assert extension_for_mime_type("application/pdf") == ".pdf"
    assert extension_for_mime_type("application/x-unknown") == ".bin"


# ----------------------------------------------------------------------- CRUD


def test_add_and_get_text_memory(store):
    memory = store.add(
        title="  Deploy   runbook ",
        mime_type="text/plain",
        text="Run make deploy",
        tags=["ops", "deploy", "OPS"],
    )
    assert memory.title == "Deploy runbook"
    assert memory.tags == ["deploy", "ops"]
    assert memory.text_content == "Run make deploy"
    assert memory.filename is None
    assert memory.mime_type == "text/plain"
    assert memory.sha256

    fetched = store.get(memory.id)
    assert fetched == memory


def test_text_only_memory_defaults_to_text_plain(store):
    memory = store.add(title="Plain note", text="just text")
    assert memory.mime_type == "text/plain"
    assert store.get(memory.id).mime_type == "text/plain"


def test_add_and_get_file_memory_stores_file_on_disk(store):
    blob = b"\x89PNG\r\n\x1a\n" + bytes(range(32))
    memory = store.add(title="Diagram", mime_type="image/png", filename=blob, tags="design, ops")

    expected_name = f"{hashlib.sha256(blob).hexdigest()}.png"
    assert memory.filename == expected_name
    assert memory.text_content is None
    assert memory.mime_type == "image/png"

    # File is on disk under the files dir, named <sha256>.<ext>; DB has no bytes.
    assert (store.files_dir / expected_name).read_bytes() == blob
    assert store.read_file(expected_name) == blob

    with store._connect() as conn:
        row = conn.execute(
            "SELECT filename, typeof(filename) FROM memories WHERE id = ?", (memory.id,)
        ).fetchone()
        assert row["filename"] == expected_name


def test_memory_can_hold_text_and_file_together(store):
    blob = b"raw bytes"
    memory = store.add(
        title="Both",
        mime_type="application/octet-stream",
        text="caption text",
        filename=blob,
        tags=["mix"],
    )
    assert memory.text_content == "caption text"
    assert memory.filename.endswith(".bin")
    assert store.read_file(memory.filename) == blob

    fetched = store.get(memory.id)
    assert fetched.text_content == "caption text"
    assert fetched.filename == memory.filename
    assert fetched.summary()["text_size"] == len("caption text")
    assert "text_content" not in fetched.summary()


def test_add_requires_text_or_file(store):
    with pytest.raises(MemoryValidationError, match="at least one"):
        store.add(title="Empty", mime_type="text/plain")


def test_validation_errors(store):
    with pytest.raises(MemoryValidationError, match="title must not be empty"):
        store.add(title="   ", mime_type="text/plain", text="x")
    with pytest.raises(MemoryValidationError, match="text content must not be empty"):
        store.add(title="t", mime_type="text/plain", text="  ")
    with pytest.raises(MemoryValidationError, match="file content must not be empty"):
        store.add(title="t", mime_type="image/png", filename=b"")
    with pytest.raises(MemoryValidationError, match="title is too long"):
        store.add(title="x" * 501, mime_type="text/plain", text="x")
    with pytest.raises(MemoryValidationError, match="mime_type is required when file content"):
        store.add(title="t", filename=b"abc")
    with pytest.raises(MemoryValidationError, match="not a valid MIME type"):
        store.add(title="t", mime_type="nonsense", text="x")
    with pytest.raises(MemoryValidationError, match="title must be a string"):
        store.add(title=123, mime_type="text/plain", text="x")  # type: ignore[arg-type]
    with pytest.raises(MemoryValidationError, match="text must be a string"):
        store.add(title="t", mime_type="text/plain", text=123)  # type: ignore[arg-type]
    with pytest.raises(MemoryValidationError, match="file content must be bytes"):
        store.add(title="t", mime_type="image/png", filename="not bytes")  # type: ignore[arg-type]


def test_read_file_missing_raises(store):
    with pytest.raises(MemoryStoreError, match="is missing"):
        store.read_file("does-not-exist.bin")


def test_connect_ignores_rollback_failure(store):
    with pytest.raises(RuntimeError, match="boom"):
        with store._connect(write=True) as conn:
            conn.execute("ROLLBACK")
            raise RuntimeError("boom")


# --------------------------------------------------------------------- search


def test_search_matches_title_and_text_phrases(store):
    store.add(
        title="Deploy runbook",
        mime_type="text/plain",
        text="Run make deploy then verify the quick brown fox.",
        tags=["ops", "deploy"],
    )
    store.add(
        title="Cooking", mime_type="text/plain", text="Boil pasta for ten minutes.", tags=["food"]
    )
    store.add(
        title="Arch",
        mime_type="text/plain",
        text="architecture diagram for billing",
        tags=["design"],
    )

    def titles(res):
        return [m["title"] for m in res["memories"]]

    assert titles(store.search_memories(phrases=["quick"])) == ["Deploy runbook"]
    assert titles(store.search_memories(phrases=["brown fox"])) == ["Deploy runbook"]  # phrase
    assert titles(store.search_memories(phrases=["quick", "brown"])) == ["Deploy runbook"]
    # Every phrase must match.
    assert store.search_memories(phrases=["brown", "pasta"])["total"] == 0
    assert titles(store.search_memories(phrases=["architecture"])) == ["Arch"]
    assert titles(store.search_memories(phrases=["deploy"])) == ["Deploy runbook"]  # title

    # Tags are a filter, not phrase-matched.
    assert store.search_memories(phrases=["design"])["total"] == 0
    assert store.search_memories(phrases=["ops"])["total"] == 0
    assert titles(store.search_memories(phrases=["architecture"], tags=["design"])) == ["Arch"]
    assert store.search_memories(phrases=["architecture"], tags=["food"])["total"] == 0

    # LIKE wildcards typed by the user are treated literally.
    assert store.search_memories(phrases=["%"])["total"] == 0
    assert store.search_memories(phrases=["_"])["total"] == 0


def test_search_treats_backslash_literally(store):
    store.add(title="Windows path", mime_type="text/plain", text=r"C:\Users\demo")
    assert store.search_memories(phrases=[r"\Users"])["total"] == 1
    # A bare backslash is not a LIKE escape and must not match everything.
    assert store.search_memories(phrases=["a\\b"])["total"] == 0


def test_phrases_are_normalized(store):
    store.add(title="T", mime_type="text/plain", text="hello world")
    # Whitespace, empties and duplicates are dropped; order is preserved.
    assert store.search_memories(phrases=["  hello  ", "", "   ", "HELLO", "world"])["phrases"] == [
        "hello",
        "world",
    ]
    # A bare string is accepted as a single phrase.
    assert store.search_memories(phrases="hello world")["total"] == 1
    # No phrases errors instead of browsing.
    with pytest.raises(MemoryValidationError, match="at least one non-empty phrase"):
        store.search_memories(phrases=[])
    with pytest.raises(MemoryValidationError, match="at least one non-empty phrase"):
        store.search_memories(phrases=["   "])


def test_search_browses_only_through_list_memories(store):
    store.add(title="A", mime_type="text/plain", text="alpha", tags=["shared"])
    assert store.list_memories()["total"] == 1
    assert store.list_memories(tags=["shared"])["total"] == 1


def test_search_filters_apply_with_phrases(store):
    store.add(title="Deploy text", mime_type="text/plain", text="pipeline", tags=["ops"])
    store.add(
        title="Deploy diagram",
        mime_type="text/plain",
        text="architecture",
        tags=["ops", "design"],
    )

    found = store.search_memories(phrases=["deploy"], tags=["design"])
    assert found["total"] == 1
    assert found["memories"][0]["title"] == "Deploy diagram"


def test_pagination_and_limits(store):
    for i in range(5):
        store.add(title=f"Note {i}", mime_type="text/plain", text=f"body {i}")

    page1 = store.list_memories(limit=2)
    page2 = store.list_memories(limit=2, offset=2)
    assert page1["total"] == 5
    assert len(page1["memories"]) == 2
    assert {m["id"] for m in page1["memories"]}.isdisjoint({m["id"] for m in page2["memories"]})

    with pytest.raises(MemoryValidationError, match="limit"):
        store.list_memories(limit=0)
    with pytest.raises(MemoryValidationError, match="limit"):
        store.list_memories(limit=101)
    with pytest.raises(MemoryValidationError, match="offset"):
        store.list_memories(offset=-1)


# --------------------------------------------------------------------- forget


def test_forget_hides_memory_but_keeps_row(store):
    mem = store.add(title="Unique title", mime_type="text/plain", text="unicorn", tags=["rare"])
    assert store.search_memories(phrases=["unicorn"])["total"] == 1

    forgotten = store.forget(mem.id)
    assert forgotten.id == mem.id
    assert store.search_memories(phrases=["unicorn"])["total"] == 0
    assert store.list_memories()["total"] == 0
    assert store.list_tags()["tags"] == []
    with pytest.raises(MemoryNotFoundError):
        store.get(mem.id)
    with pytest.raises(MemoryNotFoundError):
        store.forget(mem.id)

    # The row itself is still present with status=1.
    with store._connect() as conn:
        row = conn.execute(
            "SELECT status, text_content FROM memories WHERE id = ?", (mem.id,)
        ).fetchone()
        assert row["status"] == 1
        assert row["text_content"] == "unicorn"


def test_forgotten_memories_are_excluded_from_tag_filters(store):
    keep = store.add(title="Keep", mime_type="text/plain", text="alpha", tags=["shared"])
    gone = store.add(title="Gone", mime_type="text/plain", text="beta", tags=["shared", "gone-tag"])

    store.forget(gone.id)

    assert store.list_memories(tags=["shared"])["total"] == 1
    assert store.list_memories(tags=["gone-tag"])["total"] == 0
    assert store.list_tags()["tags"] == ["shared"]
    assert store.get(keep.id).title == "Keep"


# ------------------------------------------------------------------- metadata


def test_list_tags(store):
    store.add(title="A", mime_type="text/plain", text="x", tags=["Ops", "deploy"])
    store.add(title="B", mime_type="image/png", filename=b"1234", tags=["design", "ops"])

    tags = store.list_tags()
    # The shared tags table is case-insensitively unique and keeps the first-seen spelling.
    assert tags["tags"] == ["deploy", "design", "Ops"]


def test_memory_summary_hides_internal_fields(store):
    binary = store.add(title="B", mime_type="image/png", filename=b"secretbytes")
    summary = binary.summary()
    # Internal storage details are not part of the public summary.
    assert "filename" not in summary
    assert "mime_type" not in summary
    assert "sha256" not in summary
    # But whether binary content exists is exposed.
    assert summary["has_binary"] is True
    assert summary["text_size"] == 0
    assert "binary_content" not in summary
    assert "text_content" not in summary

    text = store.add(title="T", mime_type="text/plain", text="x" * 1000)
    assert text.summary()["text_size"] == 1000
    assert "text_content" not in text.summary()
    assert text.summary()["has_binary"] is False


# ---------------------------------------------------------------- persistence


def test_data_survives_reopen(tmp_path):
    db = tmp_path / "db.sqlite3"
    first = MemoryStore(db)
    mem = first.add(
        title="Persisted", mime_type="text/plain", text="persistent walrus", tags=["keep"]
    )
    file_mem = first.add(title="Blob", mime_type="image/png", filename=b"\x00\x01\x02")
    forgotten = first.add(title="Gone", mime_type="text/plain", text="ephemeral dodo")
    first.forget(forgotten.id)

    second = MemoryStore(db)
    assert second.get(mem.id).text_content == "persistent walrus"
    reopened = second.get(file_mem.id)
    assert reopened.filename == file_mem.filename
    assert reopened.filename is not None
    assert second.read_file(reopened.filename) == b"\x00\x01\x02"
    assert second.search_memories(phrases=["walrus"])["total"] == 1
    assert second.search_memories(phrases=["dodo"])["total"] == 0
    assert second.list_memories()["total"] == 2


# --------------------------------------------------------------------- tag tables


def test_tags_live_in_their_own_tables(store):
    a = store.add(title="A", mime_type="text/plain", text="x", tags=["ops", "deploy"])
    b = store.add(title="B", mime_type="text/plain", text="y", tags=["ops", "design"])

    with store._connect() as conn:
        # memories has no tags column
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(memories)")}
        assert "tags" not in columns

        tags = conn.execute("SELECT id, tag FROM tags ORDER BY tag").fetchall()
        assert [row["tag"] for row in tags] == ["deploy", "design", "ops"]
        tag_ids = {row["tag"]: row["id"] for row in tags}

        relations = conn.execute(
            "SELECT memory_id, tag_id FROM memory_tags ORDER BY memory_id, tag_id"
        ).fetchall()
        assert {(r["memory_id"], r["tag_id"]) for r in relations} == {
            (a.id, tag_ids["deploy"]),
            (a.id, tag_ids["ops"]),
            (b.id, tag_ids["design"]),
            (b.id, tag_ids["ops"]),
        }  # "ops" is shared by both memories


def test_tag_column_is_case_insensitively_unique(store):
    store.add(title="A", mime_type="text/plain", text="x", tags=["Ops"])
    store.add(title="B", mime_type="text/plain", text="y", tags=["ops"])
    with store._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0] == 1
    assert store.list_tags()["tags"] == ["Ops"]


def test_unused_tags_are_not_removed_when_memory_is_forgotten(store):
    a = store.add(title="A", mime_type="text/plain", text="x", tags=["shared", "only-a"])
    store.add(title="B", mime_type="text/plain", text="y", tags=["shared"])

    store.forget(a.id)
    with store._connect() as conn:
        # rows stay in tags/memory_tags, but are invisible to list_tags
        assert {r["tag"] for r in conn.execute("SELECT tag FROM tags")} == {"shared", "only-a"}
    assert store.list_tags()["tags"] == ["shared"]


def test_filter_and_search_use_relation_tables(store):
    store.add(
        title="Deploy notes", mime_type="text/plain", text="pipeline steps", tags=["ops", "deploy"]
    )
    store.add(title="Diagram", mime_type="image/png", filename=b"img", tags=["ops", "design"])

    by_tag = store.list_memories(tags=["design"])
    assert by_tag["total"] == 1
    assert by_tag["memories"][0]["title"] == "Diagram"

    both = store.list_memories(tags=["ops", "deploy"])
    assert both["total"] == 1

    by_query = store.search_memories(phrases=["deploy"])
    assert by_query["total"] == 1
    assert by_query["memories"][0]["title"] == "Deploy notes"
