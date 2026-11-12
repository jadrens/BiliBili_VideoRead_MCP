import sys
from unittest.mock import Mock

import httpx2
import pytest
from mcp import Client, ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from videoread_mcp import api
from videoread_mcp import server as module

NAMES = {"extract_bilibili_video", "extract_bilibili_comments", "extract_bilibili_danmaku"}


async def test_v2_catalog_and_native_argument_validation(monkeypatch):
    read = Mock(return_value="# Captions")
    monkeypatch.setattr(module, "_video", read)
    monkeypatch.setattr(module.auth, "effective_cookie_str", lambda: "")
    server = module.create_server()
    assert isinstance(server, MCPServer)
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == NAMES
        assert all(t.annotations.read_only_hint for t in tools.values())
        assert all(t.output_schema for t in tools.values())
        result = await client.call_tool("extract_bilibili_video", {"url": "BV1y8Eu6EExD", "page": 2})
        assert not result.is_error and result.content[0].text == "# Captions"
        assert result.structured_content == {"result": "# Captions"}
        read.assert_called_once()
        result = await client.call_tool("extract_bilibili_video", {"url": "x", "page": 0})
        assert result.is_error
        assert read.call_count == 1
        result = await client.call_tool("extract_bilibili_comments", {"url": "x", "max_comments": 1000})
        assert result.is_error


async def test_api_errors_are_real_mcp_errors(monkeypatch):
    monkeypatch.setattr(module, "_comments", Mock(side_effect=api.APIError("Login expired")))
    monkeypatch.setattr(module.auth, "effective_cookie_str", lambda: "")
    async with Client(module.create_server()) as client:
        result = await client.call_tool("extract_bilibili_comments", {"url": "BV1y8Eu6EExD"})
        assert result.is_error and "Login expired" in result.content[0].text


async def test_streamable_http_initialize_catalog_and_call(monkeypatch):
    monkeypatch.setattr(module, "_danmaku", Mock(return_value="# Danmaku"))
    monkeypatch.setattr(module.auth, "effective_cookie_str", lambda: "")
    app = module.create_server().streamable_http_app(host="127.0.0.1", stateless_http=True, json_response=True)
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http:
            async with streamable_http_client("http://127.0.0.1:8000/mcp", http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as client:
                    await client.initialize()
                    assert {t.name for t in (await client.list_tools()).tools} == NAMES
                    result = await client.call_tool("extract_bilibili_danmaku", {"url": "BV1y8Eu6EExD"})
                    assert not result.is_error and result.content[0].text == "# Danmaku"


@pytest.mark.parametrize("args", [[], ["server"]])
async def test_real_stdio_entrypoints_initialize_and_validate(args):
    params = StdioServerParameters(command=sys.executable, args=["-m", "videoread_mcp", *args])
    async with stdio_client(params) as streams:
        async with ClientSession(streams[0], streams[1]) as client:
            initialized = await client.initialize()
            assert initialized.server_info.version == "0.3.0"
            assert {t.name for t in (await client.list_tools()).tools} == NAMES
            # Validation runs before any external request; stray stdout would break this exchange.
            result = await client.call_tool("extract_bilibili_video", {"url": "x", "page": -1})
            assert result.is_error


def test_cli_selects_sdk2_http_transport(monkeypatch):
    run = Mock()
    monkeypatch.setattr(module.server, "run", run)
    module.main(["--transport", "http", "--port", "8123"])
    run.assert_called_once_with("streamable-http", host="127.0.0.1", port=8123)
