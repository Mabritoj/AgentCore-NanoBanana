import base64
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from mcp import Client

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


requested_paths: list[str] = []


def _fake_gemini(request: httpx.Request) -> httpx.Response:
    requested_paths.append(request.url.path)
    assert request.headers["x-goog-api-key"] == "test-key"
    body = json.loads(request.content)
    cfg = body["generationConfig"]
    assert cfg["responseModalities"] == ["TEXT", "IMAGE"]
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [
        {"text": "here you go"},
        {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG).decode()}},
    ]}}], "_echo": body})


@pytest.fixture(scope="module")
def server():
    # The streamable HTTP session manager can only be started once per process, so one server per module.
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL_PRO", "pro-from-template")  # as set by the ModelPro parameter
    from app import gemini, server as srv

    transport = httpx.MockTransport(_fake_gemini)
    monkeypatch.setattr(gemini, "_new_client", lambda: httpx.AsyncClient(transport=transport))
    srv._api_key.cache_clear()

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = srv.mcp.streamable_http_app(**srv.HTTP_OPTIONS)
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=uv.run, daemon=True)
    t.start()
    deadline = time.time() + 15
    while not uv.started:
        assert time.time() < deadline, "server failed to start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    uv.should_exit = True
    t.join(5)
    monkeypatch.undo()


async def _call(url, tool, args):
    async with Client(f"{url}/mcp") as c:
        tools = {t.name for t in (await c.list_tools()).tools}
        return tools, await c.call_tool(tool, args)


@pytest.mark.asyncio
async def test_generate_image_returns_image(server):
    tools, res = await _call(server, "generate_image", {"prompt": "a banana", "aspect_ratio": "16:9"})
    assert tools == {"generate_image", "edit_image"}
    assert not res.is_error
    img = next(c for c in res.content if c.type == "image")
    assert base64.b64decode(img.data) == PNG
    assert img.mime_type == "image/png"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "model_id"),
    [
        ({}, "gemini-3.1-flash-image"),
        ({"model": "nano-banana-3"}, "gemini-nano-banana-3"),
        ({"model": "pro"}, "pro-from-template"),
    ],
)
async def test_model_option_selects_model_id(server, args, model_id):
    _, res = await _call(server, "generate_image", {"prompt": "x", **args})
    assert not res.is_error
    assert requested_paths[-1].endswith(f"/models/{model_id}:generateContent")


@pytest.mark.asyncio
async def test_removed_legacy_model_rejected(server):
    _, res = await _call(server, "generate_image", {"prompt": "x", "model": "legacy"})
    assert res.is_error


@pytest.mark.asyncio
async def test_edit_image_rejects_bad_base64(server):
    _, res = await _call(server, "edit_image", {"prompt": "x", "images_base64": ["!!notbase64!!"]})
    assert res.is_error


@pytest.mark.asyncio
async def test_edit_image_ok(server):
    _, res = await _call(server, "edit_image", {"prompt": "blue", "images_base64": [base64.b64encode(PNG).decode()]})
    assert not res.is_error


@pytest.mark.asyncio
async def test_url_delivery_without_bucket_errors(server):
    _, res = await _call(server, "generate_image", {"prompt": "x", "delivery": "url"})
    assert res.is_error


@pytest.mark.asyncio
async def test_invalid_aspect_ratio_rejected(server):
    _, res = await _call(server, "generate_image", {"prompt": "x", "aspect_ratio": "7:3"})
    assert res.is_error


@pytest.mark.asyncio
async def test_negotiates_2026_07_28(server):
    # AgentCore Gateway's MCP Tasks support and stateless progress depend on this protocol version.
    async with Client(f"{server}/mcp") as c:
        assert c.protocol_version == "2026-07-28"
