# memory-mcp

An MCP server that gives models a persistent, local, SQLite-backed memory. It can memorize text and binary data (images, audio, PDFs, anything — and both at once), search it, update it, and remove it.

Memories live in a single SQLite file and survive across sessions and restarts.

## Quick start

```sh
python -m venv .venv
.venv/bin/pip install -e .
.venv/bin/memory-mcp --db ~/.memory_mcp/memories.sqlite3
```

Add it to an MCP client (e.g. Zed `settings.json`):

```json
{
  "context_servers": {
    "memory": {
      "command": {
        "path": "/path/to/ai-empty/.venv/bin/memory-mcp",
        "args": ["--db", "/Users/you/.memory_mcp/memories.sqlite3"],
        "env": {}
      }
    }
  }
}
```

Or, without installing, from the project root:

```json
{
  "context_servers": {
    "memory": {
      "command": {
        "path": "/path/to/ai-empty/.venv/bin/python",
        "args": ["-m", "memory_mcp", "--db", "/Users/you/.memory_mcp/memories.sqlite3"],
        "env": {}
      }
    }
  }
}
```

## Configuration

| Option | Default | Description |
| --- | --- | --- |
| `--db PATH` | `$MEMORY_MCP_DB` or `~/.memory_mcp/memories.sqlite3` | SQLite database file (created automatically). |
| `--transport` | `stdio` | `stdio`, `sse`, or `streamable-http`. |
| `--host` / `--port` | `127.0.0.1` / `8000` | Bind address for `sse` / `streamable-http`. |
| `--log-level` | `INFO` | Logs go to stderr so stdout stays clean for stdio transport. |

## Tools

| Tool | Purpose |
| --- | --- |
| `remember` | Store a new memory: `title`, optional `tags`, and `text` and/or `file_base64` (base64 file bytes); `mime_type` is required when `file_base64` is provided (defaults to `text/plain` for text-only memories). Both `text` and `file_base64` may be provided in the same memory. |
| `get_memory` | Read a memory by id. Text content is returned in full; file content is included only with `include_binary=true`, as base64 JSON. |
| `search_memories` | Search title and text content by a non-empty list of phrases, with optional tag filters. Use `list_memories` to browse. |
| `list_memories` | Paginated listing (newest updated first) with optional tag filters |
| `list_tags` | List all tags in use across memories (case-insensitive). |
| `forget_memory` | Delete a memory by id. |

Frequently used argument shapes:

```json
{ "tags": ["ops", "deploy"] }     // list
{ "tags": "ops, deploy" }         // comma-separated string
{ "tags": "[\"ops\",\"deploy\"]" } // JSON array string (Claude Desktop style)
```

Example `remember` call with both content types:

```json
{
  "title": "Architecture diagram",
  "mime_type": "image/png",
  "text": "Billing service overview",
  "file_base64": "<base64>",
  "tags": ["design", "png"]
}
```

Memory summaries returned by `remember`, `search_memories`, and `list_memories` include: `id`, `title`, `tags`, `has_binary` (whether a file is attached), `text_size` (character count of the text, or `0` when there is no text), `created_at`, and `updated_at`. `get_memory` additionally returns the full `text_content`. Internal storage fields (`filename`, `mime_type`, `sha256`) are not exposed.

## Database schema

The memory metadata lives in a SQLite file at `--db` (default `~/.memory_mcp/memories.sqlite3`); file content is stored on disk in a sibling directory named after the database file stem, i.e. `<db_stem>_files/` (e.g. `memories_files/`). Three tables are used: `memories`, `tags`, and the `memory_tags` relation between them.

### Migrations

The schema is defined by versioned SQL files in `memory_mcp/sql/` (`0001_initial.sql`, `0002_*.sql`, …). On startup the store applies every pending file in prefix order, each inside its own transaction, and records it in the `migrations` table:

```sql
CREATE TABLE migrations (
    crc32 INTEGER PRIMARY KEY, -- CRC32 of the migration SQL
    name TEXT NOT NULL,         -- file name, e.g. '0001_initial.sql'
    applied_at TEXT NOT NULL
);
```

Applied migrations are immutable: on startup the store hashes each SQL file and verifies it matches the version recorded in `migrations`, raising an error if an already-applied file was edited. To change the schema, add a new numbered file.

### `memories` table

One row per memory. A memory can hold text, a file, or both.

| Column | Type | Null | Description |
| --- | --- | --- | --- |
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | no | Memory id returned by `remember`, accepted by `get_memory` / `forget_memory`. |
| `title` | `TEXT` | no | Short descriptive title; normalized whitespace, ≤ 500 chars. |
| `text_content` | `TEXT` | yes | Full text content, or `NULL` when the memory has no text. |
| `filename` | `TEXT` | yes | Name of the stored file on disk (`<sha256>.<extension>`), or `NULL` when the memory has no file. |
| `mime_type` | `TEXT` | no | MIME type of the memory. Required on `remember` when `file_base64` is provided (determines the file extension); defaults to `text/plain` for text-only memories. |
| `sha256` | `TEXT` | no | Hex SHA-256 of the content (text UTF-8 bytes and/or the stored file's sha256). |
| `created_at` | `TEXT` | no | UTC ISO-8601 timestamp, set on insert. |
| `updated_at` | `TEXT` | no | UTC ISO-8601 timestamp, set on insert. |
| `status` | `INTEGER` | no | `0` (active) or `1` (forgotten), default `0`. Set to `1` by `forget_memory`; non-zero rows are excluded from every query. |

### `tags` table

One row per unique tag; shared across memories.

| Column | Type | Null | Description |
| --- | --- | --- | --- |
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | no | Tag id referenced by `memory_tags.tag_id`. |
| `tag` | `TEXT UNIQUE COLLATE NOCASE` | no | The tag text, ≤ 100 chars. Unique case-insensitively, so `Ops` and `ops` are the same tag. |

### `memory_tags` table

The many-to-many relation between memories and tags.

| Column | Type | Null | Description |
| --- | --- | --- | --- |
| `memory_id` | `INTEGER` | no | References `memories(id)` (`ON DELETE CASCADE`). |
| `tag_id` | `INTEGER` | no | References `tags(id)` (`ON DELETE CASCADE`). |

The composite primary key `(memory_id, tag_id)` prevents duplicate links.

```sql
CREATE TABLE memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    text_content TEXT,
    filename TEXT,
    mime_type TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag TEXT NOT NULL UNIQUE COLLATE NOCASE
);

CREATE TABLE memory_tags (
    memory_id INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (memory_id, tag_id)
);

CREATE INDEX idx_memory_tags_tag_id ON memory_tags (tag_id);
```

### Files on disk

Binary content is not stored in SQLite. `remember` writes the decoded bytes to the files directory as `<sha256>.<extension>`, where `<extension>` is derived from the required `mime_type` (e.g. `image/png` → `.png`, `application/pdf` → `.pdf`, unknown types → `.bin`). The `memories.filename` column stores that name, and `sha256` is the file's hash.

Files are content-addressed and written atomically (temp file + rename). A file that is already present is reused, so identical content is stored once. Forgetting a memory does not delete the file.

### Example row shapes

```sql
-- memories
id=1 title='Deploy runbook' text_content='Run make deploy...' filename=NULL mime_type='text/plain' status=0
id=2 title='Architecture diagram' text_content=NULL filename='<sha256>.png' mime_type='image/png' status=1  -- forgotten

-- tags
tag_id=1 tag='ops'
tag_id=2 tag='deploy'
tag_id=3 tag='design'

-- memory_tags (memory 1 has tags ops, deploy; memory 2 has ops, design)
memory_id=1 tag_id=1
memory_id=1 tag_id=2
memory_id=2 tag_id=1
memory_id=2 tag_id=3
```

## How it works

- **Storage** — one `memories` table holds metadata; `text_content` and `filename` are independent nullable columns, so a memory may have text, a file, or both. File bytes live on disk as `<sha256>.<extension>` next to the database.
- **Forgetting** — `forget_memory` sets `status = 1` instead of deleting the row. The row and its tag links remain in the database, but every query (`get_memory`, `search_memories`, `list_memories`, `list_tags`) filters out rows with `status != 0`.
- **Search** — `search_memories` takes a list of phrases; each phrase is matched as a whole substring against `title` and `text_content` using SQL `LIKE` (case-insensitive for ASCII), treating user input literally (`%` and `_` are escaped), and every phrase must match somewhere in the memory. Tags are used only as a filter (`tags=`), not phrase-matched. Results are ordered newest-updated first.
- **Concurrency** — WAL mode and per-operation connections; writes use `BEGIN IMMEDIATE`.
- **Errors** — invalid input and missing ids come back as model-readable tool errors (`is_error=true`), never tracebacks.

## Development

```sh
.venv/bin/pip install -e ".[dev]"   # pytest, coverage, ruff, mypy
.venv/bin/python -m pytest
```

Run the tests with branch coverage:

```sh
.venv/bin/coverage run -m pytest
.venv/bin/coverage report -m
```

Or in one line, showing the missing lines per file:

```sh
.venv/bin/coverage run -m pytest -q && .venv/bin/coverage report -m
```

Lint and type-check:

```sh
.venv/bin/ruff check memory_mcp tests
.venv/bin/mypy
```

Tests cover the storage layer (validation, tags, search semantics, pagination, forgetting, persistence across reopen, on-disk file naming) and the MCP surface (tool listing, text/file/combined lifecycles, error cases, argument coercion, and a real stdio subprocess round trip).

## Releases

Releases are manual: **Actions → Release → Run workflow** on `dev`. The workflow runs lint, type-check and tests at 100% coverage, builds the wheel with `python -m build --wheel`, generates a `.sha256` checksum for it, and creates a GitHub Release tagged with `v<version>` from `pyproject.toml` (override with the `tag` input), attaching `memory_mcp-<version>-py3-none-any.whl` and `memory_mcp-<version>-py3-none-any.sha256` to the release. The version in `pyproject.toml` and `memory_mcp.__version__` must match, and the tag must not already exist.

To install a published wheel:

```sh
pip install https://github.com/vane/memory_mcp/releases/latest/download/memory_mcp-<version>-py3-none-any.whl
```

Replace `<version>` with the version shown on the release page.

To verify the download's checksum, fetch the `.sha256` file from the same release and run:

```sh
curl -LO https://github.com/vane/memory_mcp/releases/latest/download/memory_mcp-<version>-py3-none-any.whl
curl -LO https://github.com/vane/memory_mcp/releases/latest/download/memory_mcp-<version>-py3-none-any.sha256
sha256sum -c memory_mcp-<version>-py3-none-any.sha256
```

(On macOS use `shasum -a 256 -c memory_mcp-<version>-py3-none-any.sha256`.)

## Limits

- Pages are capped at 100 results (`limit` 1–100).
- Titles ≤ 500 chars, tags ≤ 100 chars (≤ 100 tags per memory).
- Binary payloads are transported as base64, so very large blobs are bounded by the MCP transport's message limits.
