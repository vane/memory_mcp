"""End-to-end MCP tests: in-process client calls plus a stdio subprocess round trip."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import TextContent

import memory_mcp.server as server_module
from memory_mcp.server import _parse_args, _run, create_server, main

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(range(16))


async def _call(client: Client, name: str, args: dict[str, Any] | None = None):
    return await client.call_tool(name, args or {})


def _text_json(result) -> dict:
    """Parse the first text block of a tool result as JSON."""
    assert isinstance(result.content[0], TextContent)
    return json.loads(result.content[0].text)


def test_tools_are_listed_with_annotations(tmp_path):
    server = create_server(tmp_path / "db.sqlite3")

    async def main():
        async with Client(server) as client:
            result = await client.list_tools()
            return {tool.name: tool for tool in result.tools}

    tools = asyncio.run(main())
    assert set(tools) == {
        "remember",
        "get_memory",
        "search_memories",
        "list_memories",
        "list_tags",
        "forget_memory",
    }
    assert tools["remember"].annotations.read_only_hint is False
    assert tools["search_memories"].annotations.read_only_hint is True
    assert tools["get_memory"].annotations.read_only_hint is True
    assert "memory_id" in tools["get_memory"].input_schema["properties"]
    assert "text" in tools["remember"].input_schema["properties"]
    assert "file_base64" in tools["remember"].input_schema["properties"]
    assert "mime_type" in tools["remember"].input_schema["properties"]
    # mime_type is only optional in the schema: required when file_base64 is set.
    assert tools["remember"].input_schema["required"] == ["title"]
    assert all(tool.description for tool in tools.values())


def test_text_memory_lifecycle(tmp_path):
    server = create_server(tmp_path / "db.sqlite3")

    async def main():
        async with Client(server) as client:
            added = await _call(
                client,
                "remember",
                {
                    "title": "Deploy runbook",
                    "mime_type": "text/plain",
                    "text": "Run make deploy then verify the quick brown fox.",
                    "tags": ["ops", "deploy"],
                },
            )
            assert not added.is_error
            memory = added.structured_content["memory"]
            memory_id = memory["id"]
            assert memory["tags"] == ["deploy", "ops"]
            assert memory["has_binary"] is False
            assert memory["text_size"] == len("Run make deploy then verify the quick brown fox.")
            assert "text_content" not in memory

            fetched = await _call(client, "get_memory", {"memory_id": memory_id})
            assert not fetched.is_error
            payload = _text_json(fetched)
            assert payload["text_content"] == "Run make deploy then verify the quick brown fox."

            found = await _call(client, "search_memories", {"phrases": ["deploy"]})
            assert found.structured_content["total"] == 1

            forgotten = await _call(client, "forget_memory", {"memory_id": memory_id})
            assert not forgotten.is_error
            assert forgotten.structured_content["deleted"]["title"] == "Deploy runbook"

            # Forgotten memory is hidden from search, listing, get and tags.
            gone = await _call(client, "search_memories", {"phrases": ["deploy"]})
            assert gone.structured_content["total"] == 0
            listing = await _call(client, "list_memories", {})
            assert listing.structured_content["total"] == 0
            gone_get = await _call(client, "get_memory", {"memory_id": memory_id})
            assert gone_get.is_error
            tags = await _call(client, "list_tags", {})
            assert tags.structured_content["tags"] == []

            # Forgetting again reports the memory as not found.
            again = await _call(client, "forget_memory", {"memory_id": memory_id})
            assert again.is_error

    asyncio.run(main())


def test_file_memory_and_combined_text_and_file(tmp_path):
    server = create_server(tmp_path / "db.sqlite3")
    image_b64 = base64.b64encode(PNG_BYTES).decode()

    async def main():
        async with Client(server) as client:
            added = await _call(
                client,
                "remember",
                {
                    "title": "Architecture diagram",
                    "mime_type": "image/png",
                    "text": "billing service diagram",
                    "file_base64": image_b64,
                    "tags": ["design", "png"],
                },
            )
            assert not added.is_error
            memory = added.structured_content["memory"]
            memory_id = memory["id"]
            assert memory["text_size"] == len("billing service diagram")
            assert memory["has_binary"] is True
            assert "text_content" not in memory
            # Internal storage details are not exposed to the model.
            assert "filename" not in memory
            assert "mime_type" not in memory
            assert "sha256" not in memory

            # Metadata + text, file omitted by default.
            meta_only = await _call(client, "get_memory", {"memory_id": memory_id})
            assert len(meta_only.content) == 1
            payload = _text_json(meta_only)
            assert payload["text_content"] == "billing service diagram"
            assert "omitted" in payload["note"]

            # File content comes back as base64 text (read from disk).
            fetched = await _call(
                client, "get_memory", {"memory_id": memory_id, "include_binary": True}
            )
            base = _text_json(fetched)
            assert base["text_content"] == "billing service diagram"
            bin_payload = json.loads(fetched.content[1].text)
            assert bin_payload["encoding"] == "base64"
            assert base64.b64decode(bin_payload["content_base64"]) == PNG_BYTES

            # File-only memory.
            blob = await _call(
                client,
                "remember",
                {"title": "Raw blob", "mime_type": "image/png", "file_base64": image_b64},
            )
            blob_id = blob.structured_content["memory"]["id"]
            assert blob.structured_content["memory"]["has_binary"] is True
            assert blob.structured_content["memory"]["text_size"] == 0
            assert "filename" not in blob.structured_content["memory"]
            blob_fetched = await _call(
                client, "get_memory", {"memory_id": blob_id, "include_binary": True}
            )
            assert json.loads(blob_fetched.content[1].text)["content_base64"] == image_b64

            # The file lives on disk next to the database, named <sha256>.png.
            disk_files = list((tmp_path / "db_files").glob("*.png"))
            assert len(disk_files) == 1
            assert disk_files[0].read_bytes() == PNG_BYTES
            assert len(disk_files[0].stem) == 64  # sha256 hex digest

            # File memories are searchable through their title/tags.
            found = await _call(client, "search_memories", {"phrases": ["billing"]})
            assert found.structured_content["memories"][0]["id"] == memory_id

    asyncio.run(main())


def test_error_cases_are_model_readable(tmp_path):
    server = create_server(tmp_path / "db.sqlite3")

    async def main():
        async with Client(server) as client:
            cases: list[tuple[str, dict[str, Any]]] = [
                ("get_memory", {"memory_id": 12345}),
                ("forget_memory", {"memory_id": 12345}),
                ("remember", {"title": "  ", "mime_type": "text/plain", "text": "x"}),
                ("remember", {"title": "T", "mime_type": "text/plain", "text": "   "}),
                ("remember", {"title": "T", "mime_type": "text/plain"}),
                (
                    "remember",
                    {"title": "T", "mime_type": "image/png", "file_base64": "!!!bad!!!"},
                ),
                (
                    "remember",
                    {"title": "T", "file_base64": "aGVsbG8="},
                ),  # mime_type missing for a file
            ]
            results = []
            for name, args in cases:
                results.append(await _call(client, name, args))
            return results

    for result in asyncio.run(main()):
        assert result.is_error
        assert "Error executing tool" in result.content[0].text
        assert "Traceback" not in result.content[0].text


def test_argument_validation_is_enforced(tmp_path):
    server = create_server(tmp_path / "db.sqlite3")

    async def main():
        async with Client(server) as client:
            zero_id = await _call(client, "get_memory", {"memory_id": 0})
            big_limit = await _call(client, "list_memories", {"limit": 500})
            return zero_id, big_limit

    for result in asyncio.run(main()):
        assert result.is_error


def test_string_arguments_from_clients_are_coerced(tmp_path):
    """Clients like Claude Desktop often send lists as JSON strings."""
    server = create_server(tmp_path / "db.sqlite3")

    async def main():
        async with Client(server) as client:
            added = await _call(
                client,
                "remember",
                {
                    "title": "Coerced",
                    "mime_type": "text/plain",
                    "text": "hello",
                    "tags": '["Alpha", "beta"]',
                },
            )
            assert not added.is_error
            assert added.structured_content["memory"]["tags"] == ["Alpha", "beta"]

            browsed = await _call(client, "list_memories", {"tags": "alpha"})
            assert browsed.structured_content["total"] == 1

    asyncio.run(main())


def test_stdio_subprocess_round_trip(tmp_path):
    """The real entry point works over stdio, as an MCP client would launch it."""
    db_path = tmp_path / "stdio-db.sqlite3"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "memory_mcp", "--db", str(db_path)],
        env={"MEMORY_MCP_DB": str(db_path)},
        cwd=str(Path(__file__).resolve().parent.parent),
    )

    async def main():
        async with Client(params) as client:
            tools = await client.list_tools()
            assert "remember" in {t.name for t in tools.tools}

            added = await client.call_tool(
                "remember",
                {
                    "title": "Stdio note",
                    "mime_type": "text/plain",
                    "text": "stored over stdio transport: penguin",
                    "tags": ["stdio"],
                },
            )
            assert not added.is_error
            memory_id = added.structured_content["memory"]["id"]

            found = await client.call_tool("search_memories", {"phrases": ["penguin"]})
            assert found.structured_content["total"] == 1

            return memory_id, db_path.exists()

    memory_id, file_created = asyncio.run(main())
    assert memory_id == 1
    assert file_created


def test_run_converts_sqlite_errors():
    def action():
        raise sqlite3.OperationalError("disk I/O error")

    with pytest.raises(ToolError, match="Database error: disk I/O error"):
        _run(action)


def test_parse_args_defaults_and_overrides(monkeypatch, tmp_path):
    monkeypatch.delenv("MEMORY_MCP_DB", raising=False)
    defaults = _parse_args([])
    assert defaults.transport == "stdio"
    assert defaults.host == "127.0.0.1"
    assert defaults.port == 8000
    assert defaults.log_level == "INFO"

    overrides = _parse_args(
        [
            "--db",
            str(tmp_path / "x.sqlite3"),
            "--transport",
            "sse",
            "--host",
            "0.0.0.0",
            "--port",
            "9000",
            "--log-level",
            "DEBUG",
        ]
    )
    assert overrides.db == str(tmp_path / "x.sqlite3")
    assert overrides.transport == "sse"
    assert overrides.host == "0.0.0.0"
    assert overrides.port == 9000
    assert overrides.log_level == "DEBUG"


def test_parse_args_uses_env_db(monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DB", "/tmp/from-env.sqlite3")
    assert _parse_args([]).db == "/tmp/from-env.sqlite3"


def test_main_module_exposes_main():
    import importlib

    module = importlib.import_module("memory_mcp.__main__")
    assert module.main is server_module.main


class _FakeServer:
    def __init__(self):
        self.calls: list[dict[str, Any]] = []

    def run(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


@pytest.mark.parametrize(
    ("transport", "expected_kwargs"),
    [
        ("stdio", {"transport": "stdio"}),
        ("sse", {"transport": "sse", "host": "127.0.0.1", "port": 8000}),
        (
            "streamable-http",
            {"transport": "streamable-http", "host": "127.0.0.1", "port": 8000},
        ),
    ],
)
def test_main_runs_selected_transport(monkeypatch, tmp_path, transport, expected_kwargs):
    fake = _FakeServer()
    monkeypatch.setattr(server_module, "build_server", lambda store: fake)
    main(["--db", str(tmp_path / "m.sqlite3"), "--transport", transport])
    assert fake.calls == [expected_kwargs]
    assert (tmp_path / "m.sqlite3").exists()
