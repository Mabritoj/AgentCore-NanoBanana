import base64
import io
import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import uvicorn
from botocore.credentials import Credentials, RefreshableCredentials
from botocore.exceptions import ClientError
from mcp import Client

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


requested_paths: list[str] = []
request_bodies: list[dict] = []
gemini_image = {0: PNG}  # what the fake Gemini returns


def _fake_gemini(request: httpx.Request) -> httpx.Response:
    requested_paths.append(request.url.path)
    assert request.headers["x-goog-api-key"] == "test-key"
    body = json.loads(request.content)
    request_bodies.append(body)
    if body["contents"][0]["parts"][0]["text"] == "make Gemini fail":
        return httpx.Response(429, text="quota exceeded")
    cfg = body["generationConfig"]
    assert cfg["responseModalities"] == ["TEXT", "IMAGE"]
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [
        {"text": "here you go"},
        {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(gemini_image[0]).decode()}},
    ]}}],
        "modelVersion": "flash-from-gemini",
        "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 1290, "thoughtsTokenCount": 10},
    })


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
    app = srv.create_app()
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
    assert tools == {"generate_image", "edit_image", "get_image_link"}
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


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def _get(self, key, operation):
        if key not in self.objects:  # S3's answer when the role has no s3:ListBucket
            raise ClientError({"Error": {"Code": "403"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, operation)
        return self.objects[key]

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self._get(Key, "GetObject"))}

    def head_object(self, Bucket, Key):
        self._get(Key, "HeadObject")

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        return f"https://{Params['Bucket']}.example/{Params['Key']}?signed"


@pytest.fixture
def s3(server, monkeypatch):
    from app import server as srv

    fake = FakeS3()
    monkeypatch.setattr(srv, "IMAGE_BUCKET", "bucket")
    monkeypatch.setattr(srv, "IMAGE_PREFIX", "nanobanana/prd/images/")
    monkeypatch.setattr(srv, "DEFAULT_DELIVERY", "both")
    monkeypatch.setattr(srv, "_s3", lambda: fake)
    monkeypatch.setattr(srv, "_aws", lambda: type("Session", (), {"get_credentials": lambda self: None})())
    return fake


def _texts(res):
    return "\n".join(c.text for c in res.content if c.type == "text")


def _image_id(res):
    return next(c.text for c in res.content if c.type == "text" and c.text.startswith("Image ID: "))[10:]


@pytest.mark.asyncio
async def test_result_has_id_link_and_image(server, s3):
    _, res = await _call(server, "generate_image", {"prompt": "x"})
    assert not res.is_error
    assert s3.objects == {"nanobanana/prd/images/" + _image_id(res): PNG}
    assert f"https://bucket.example/nanobanana/prd/images/{_image_id(res)}?signed" in _texts(res)
    assert any(c.type == "image" for c in res.content)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["both", "inline"])
@pytest.mark.parametrize(("extra_bytes", "is_inline"), [(0, True), (1, False)])
async def test_result_stays_under_gateway_limit(server, s3, monkeypatch, delivery, extra_bytes, is_inline):
    from app import server as srv

    monkeypatch.setitem(gemini_image, 0, PNG.ljust(srv.MAX_INLINE_BYTES + extra_bytes, b"0"))
    _, res = await _call(server, "generate_image", {"prompt": "x", "delivery": delivery})
    assert not res.is_error
    assert any(c.type == "image" for c in res.content) == is_inline
    assert len(res.model_dump_json(by_alias=True)) < 6_000_000
    if not is_inline:
        assert "too large" in _texts(res) and "?signed" in _texts(res)


@pytest.mark.asyncio
async def test_edit_by_image_id(server, s3):
    _, made = await _call(server, "generate_image", {"prompt": "x"})
    _, res = await _call(server, "edit_image", {"prompt": "blue", "image_ids": [_image_id(made)]})
    assert not res.is_error
    parts = request_bodies[-1]["contents"][0]["parts"]
    assert parts[1]["inline_data"] == {"mime_type": "image/png", "data": base64.b64encode(PNG).decode()}
    assert _image_id(res) != _image_id(made)


@pytest.mark.asyncio
async def test_edit_needs_an_image(server, s3):
    _, res = await _call(server, "edit_image", {"prompt": "x"})
    assert res.is_error


@pytest.mark.asyncio
async def test_edit_rejects_large_base64(server, s3, monkeypatch):
    from app import server as srv

    monkeypatch.setattr(srv, "MAX_INLINE_BYTES", len(PNG))
    images = [base64.b64encode(PNG).decode()]
    _, res = await _call(server, "edit_image", {"prompt": "x", "images_base64": images})
    assert not res.is_error
    _, res = await _call(server, "edit_image", {"prompt": "x", "images_base64": images * 2})
    assert res.is_error


@pytest.mark.asyncio
async def test_get_image_link(server, s3):
    _, made = await _call(server, "generate_image", {"prompt": "x"})
    _, res = await _call(server, "get_image_link", {"image_id": _image_id(made)})
    assert not res.is_error
    assert _image_id(made) + "?signed" in _texts(res)


@pytest.mark.asyncio
@pytest.mark.parametrize("image_id", [
    "2026/01/01/" + "0" * 32 + ".png",  # well-formed, but not stored
    "../../../other-app/secret.png",
    "2026/01/01/" + "0" * 32 + ".png/../x",
])
@pytest.mark.parametrize(("tool", "arg"), [("get_image_link", "image_id"), ("edit_image", "image_ids")])
async def test_unknown_or_malformed_image_id(server, s3, tool, arg, image_id):
    s3.objects["other-app/secret.png"] = PNG
    args = {arg: image_id} if tool == "get_image_link" else {"prompt": "x", arg: [image_id]}
    _, res = await _call(server, tool, args)
    assert res.is_error
    assert "not found" in _texts(res) or "not a valid image ID" in _texts(res)


@pytest.mark.asyncio
async def test_4k_not_offered(server):
    _, res = await _call(server, "generate_image", {"prompt": "x", "resolution": "4K"})
    assert res.is_error


def test_link_expiry_is_capped_by_credentials(server):
    from app import server as srv

    now = datetime.now(timezone.utc)
    full = now + timedelta(seconds=srv.URL_TTL_SECONDS)

    def temporary(minutes):
        return RefreshableCredentials("a", "s", "t", now + timedelta(minutes=minutes), lambda: None, "test")

    assert srv._link_expiry(temporary(20), now) == now + timedelta(minutes=20)
    assert srv._link_expiry(temporary(600), now) == full
    assert srv._link_expiry(Credentials("a", "s"), now) == full


@pytest.fixture
def event_lines(server):
    """The raw lines written for the dashboard."""
    from app import server as srv

    stream, handler = io.StringIO(), srv.events.handlers[0]
    original = handler.setStream(stream)
    yield lambda: stream.getvalue().splitlines()
    handler.setStream(original)


@pytest.mark.asyncio
async def test_logs_one_json_line_per_image(server, event_lines):
    await _call(server, "generate_image", {"prompt": "a banana", "resolution": "2K"})
    [line] = event_lines()
    event = json.loads(line)
    assert event.pop("gemini_ms") >= 0
    assert event == {
        "event": "image", "tool": "generate_image", "status": "ok", "prompt": "a banana", "trace_id": "",
        "model": "flash", "model_id": "gemini-3.1-flash-image", "model_version": "flash-from-gemini",
        "resolution": "2K", "aspect_ratio": "default", "reference_images": 0, "source_image_ids": "",
        "input_tokens": 7, "output_tokens": 1300, "bytes": len(gemini_image[0]),
    }


@pytest.mark.asyncio
async def test_logs_failed_call(server, event_lines):
    _, res = await _call(server, "edit_image", {"prompt": "make Gemini fail", "images_base64": [base64.b64encode(PNG).decode()]})
    assert res.is_error
    [line] = event_lines()
    event = json.loads(line)
    assert (event["status"], event["tool"], event["reference_images"]) == ("error", "edit_image", 1)
    assert "429" in event["error"]


@pytest.mark.asyncio
async def test_log_says_where_the_image_is_and_what_it_came_from(server, s3, event_lines):
    _, made = await _call(server, "generate_image", {"prompt": "x"})
    _, edited = await _call(server, "edit_image", {"prompt": "blue", "image_ids": [_image_id(made)]})
    first, second = map(json.loads, event_lines())
    assert (first["image_id"], first["source_image_ids"]) == (_image_id(made), "")
    assert (second["image_id"], second["source_image_ids"]) == (_image_id(edited), _image_id(made))
    assert first["s3_link"] == (
        f"https://console.aws.amazon.com/s3/object/bucket?prefix=nanobanana/prd/images/{_image_id(made)}"
    )
    assert "?signed" not in "".join(event_lines())  # a presigned link would open the image for anyone reading the log


@pytest.mark.asyncio
async def test_logs_image_that_could_not_be_stored(server, s3, event_lines, monkeypatch):
    def denied(**_):
        raise ClientError({"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "PutObject")

    monkeypatch.setattr(s3, "put_object", denied)
    _, res = await _call(server, "generate_image", {"prompt": "x"})
    assert res.is_error
    [line] = event_lines()
    event = json.loads(line)
    assert (event["status"], event["output_tokens"]) == ("error", 1300)  # Gemini still charged for it
    assert "could not be stored" in event["error"]
