"""MCP server exposing a SQLite-backed persistent memory.

Run with stdio (default) or over network transports:

    python -m memory_mcp --db ~/.memory_mcp/memories.sqlite3
    python -m memory_mcp --transport streamable-http --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent, ToolAnnotations
from pydantic import Field

from . import __version__
from .storage import (
    MAX_PAGE_SIZE,
    MemoryNotFoundError,
    MemoryStore,
    MemoryStoreError,
    MemoryValidationError,
    decode_base64,
)

logger = logging.getLogger("memory_mcp")

DEFAULT_DB_PATH = Path.home() / ".memory_mcp" / "memories.sqlite3"
ENV_DB_PATH = "MEMORY_MCP_DB"

TagsInput = list[str] | str | None
PhrasesInput = list[str] | str

MemoryId = Annotated[int, Field(ge=1, description="Numeric id of the memory.")]
PhrasesParam = Annotated[
    PhrasesInput,
    Field(
        description=(
            "What to search for, e.g. [\"deploy\", \"runbook\"] or [\"quick brown\"]. "
            "Each phrase must appear as a whole substring in the title or text content, "
            "and all phrases must match. Use the tags parameter to filter by tag, or "
            "list_memories to browse without a search phrase."
        )
    ),
]
TagFilter = Annotated[
    TagsInput,
    Field(
        description=(
            "Optional tag filter: a list of tags or a comma-separated string. "
            "Tags are matched case-insensitively."
        )
    ),
]
TagsParam = Annotated[
    TagsInput,
    Field(
        description=(
            "Tags for this memory: a list of strings, a comma-separated string, "
            "or a JSON array string. Tags are stored deduplicated (case-insensitive)."
        )
    ),
]

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
ADDITIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
MUTATING = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)

INSTRUCTIONS = """\
Persistent long-term memory.

Use remember to store a memory with a title, optional tags, and text and/or
file_base64 content (base64 file bytes). A memory may hold text, a file, or both.
Pass mime_type when storing a file. Use
search_memories to find memories by phrases and/or tags, list_memories to browse,
get_memory to read a memory, and forget_memory to delete it.

Memories persist across sessions. Store durable facts or user preferences rather
than transient conversation state, and give each memory a short, descriptive title
plus tags so it can be found again later.
"""


def _run(action: Any) -> Any:
    """Execute a store operation, converting expected failures into ToolError."""
    try:
        return action()
    except (MemoryValidationError, MemoryNotFoundError) as exc:
        raise ToolError(str(exc)) from exc
    except MemoryStoreError as exc:
        raise ToolError(str(exc)) from exc
    except sqlite3.Error as exc:
        logger.exception("SQLite error while handling a memory tool call")
        raise ToolError(f"Database error: {exc}") from exc


def build_server(store: MemoryStore) -> MCPServer:
    """Create the MCP server bound to *store*."""
    mcp = MCPServer(
        name="memory-mcp",
        version=__version__,
        instructions=INSTRUCTIONS,
    )

    # ------------------------------------------------------------------ create

    @mcp.tool(
        title="Remember",
        description=(
            "Save a new memory so it can be recalled later.\n\n"
            "Provide at least one of 'text' or 'file_base64'. Both may be provided in the "
            "same memory. 'file_base64' is base64-encoded file content (e.g. for images, "
            "audio, PDFs, or any other bytes). 'mime_type' is required when 'file_base64' "
            "is provided. Returns the new memory's id and metadata."
        ),
        annotations=ADDITIVE,
    )
    def remember(
        title: Annotated[str, Field(description="Short descriptive title of the memory.")],
        text: Annotated[
            str | None, Field(description="Optional text content to remember.")
        ] = None,
        file_base64: Annotated[
            str | None,
            Field(description="Optional file content, base64-encoded."),
        ] = None,
        mime_type: Annotated[
            str | None,
            Field(
                description=(
                    "MIME type of the file content, e.g. 'image/png' or 'application/pdf'. "
                    "Required when 'file_base64' is provided."
                )
            ),
        ] = None,
        tags: TagsParam = None,
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            raw_file = decode_base64(file_base64) if file_base64 is not None else None
            memory = store.add(
                title=title,
                mime_type=mime_type,
                text=text,
                filename=raw_file,
                tags=tags,
            )
            return {"memory": memory.summary()}

        return _run(action)

    # -------------------------------------------------------------- read/query

    @mcp.tool(
        title="Get memory",
        description=(
            "Retrieve a single memory by id. Text content is returned in full as JSON.\n\n"
            "If the memory has a file, its content is included only when "
            "include_binary=true, as base64 text."
        ),
        annotations=READ_ONLY,
    )
    def get_memory(
        memory_id: MemoryId,
        include_binary: Annotated[
            bool,
            Field(
                description=("Include file content as base64 when the memory has a file.")
            ),
        ] = False,
    ) -> list[TextContent]:
        def action() -> list[TextContent]:
            memory = store.get(memory_id)
            payload: dict[str, Any] = {"memory": memory.summary()}
            if memory.text_content is not None:
                payload["text_content"] = memory.text_content
            blocks: list[TextContent] = [
                TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
            ]

            if memory.filename is None:
                return blocks

            if not include_binary:
                payload["note"] = (
                    "File content omitted. Call get_memory with include_binary=true to "
                    "retrieve it."
                )
                blocks[0] = TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
                return blocks

            encoded = base64.b64encode(store.read_file(memory.filename)).decode("ascii")
            blocks.append(
                TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "encoding": "base64",
                            "content_base64": encoded,
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            return blocks

        return _run(action)

    @mcp.tool(
        title="Search memories",
        description=(
            "Search memories by phrases, optionally filtered by tags.\n\n"
            "Phrases match title and text content only; tags are used as a filter. Every "
            "phrase must match somewhere in the memory. Use list_memories to browse "
            "without phrases."
        ),
        annotations=READ_ONLY,
    )
    def search_memories(
        phrases: PhrasesParam,
        tags: TagFilter = None,
        limit: Annotated[
            int, Field(ge=1, le=MAX_PAGE_SIZE, description="Maximum number of results (1-100).")
        ] = 20,
        offset: Annotated[
            int, Field(ge=0, description="Number of results to skip for pagination.")
        ] = 0,
    ) -> dict[str, Any]:
        return _run(
            lambda: store.search_memories(
                phrases=phrases,
                tags=tags,
                limit=limit,
                offset=offset,
            )
        )

    @mcp.tool(
        title="List memories",
        description=(
            "List memories (metadata, newest updated first), optionally filtered by tags. "
            "Returns pagination info and the total count."
        ),
        annotations=READ_ONLY,
    )
    def list_memories(
        tags: TagFilter = None,
        limit: Annotated[
            int, Field(ge=1, le=MAX_PAGE_SIZE, description="Maximum number of results (1-100).")
        ] = 20,
        offset: Annotated[
            int, Field(ge=0, description="Number of results to skip for pagination.")
        ] = 0,
    ) -> dict[str, Any]:
        return _run(
            lambda: store.list_memories(tags=tags, limit=limit, offset=offset)
        )

    @mcp.tool(
        title="List tags",
        description="List all tags in use across memories.",
        annotations=READ_ONLY,
    )
    def list_tags() -> dict[str, Any]:
        return _run(store.list_tags)

    # ------------------------------------------------------------------ delete

    @mcp.tool(
        title="Forget memory",
        description="Delete a memory by id.",
        annotations=MUTATING,
    )
    def forget_memory(memory_id: MemoryId) -> dict[str, Any]:
        memory = _run(lambda: store.forget(memory_id))
        return {"deleted": memory.summary()}

    return mcp


def create_server(db_path: str | Path | None = None) -> MCPServer:
    """Create a server using *db_path* (defaults to $MEMORY_MCP_DB or ~/.memory_mcp)."""
    resolved = db_path or os.environ.get(ENV_DB_PATH) or DEFAULT_DB_PATH
    store = MemoryStore(resolved)
    return build_server(store)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="memory-mcp",
        description="MCP server that gives models a persistent SQLite-backed memory.",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get(ENV_DB_PATH) or str(DEFAULT_DB_PATH),
        help="Path to the SQLite database file (default: $MEMORY_MCP_DB or ~/.memory_mcp/memories.sqlite3).",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "sse", "streamable-http"),
        default="stdio",
        help="Transport to serve MCP over (default: stdio).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host for sse/streamable-http.")
    parser.add_argument("--port", type=int, default=8000, help="Port for sse/streamable-http.")
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="Logging level (logs go to stderr; default: INFO).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    args = _parse_args(argv)
    logging.basicConfig(
        stream=sys.stderr,
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    db_path = Path(args.db).expanduser()
    store = MemoryStore(db_path)
    server = build_server(store)
    logger.info("memory-mcp %s using database %s (transport=%s)", __version__, db_path, args.transport)

    if args.transport == "stdio":
        server.run(transport="stdio")
    elif args.transport == "sse":
        server.run(transport="sse", host=args.host, port=args.port)
    else:
        server.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":  # pragma: no cover
    main()
