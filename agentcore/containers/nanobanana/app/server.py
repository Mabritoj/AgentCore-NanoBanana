"""MCP server exposing Google Gemini ("Nano Banana") image generation.

Runs as an AgentCore Runtime container: streamable-HTTP MCP on 0.0.0.0:8000/mcp, stateless. Built on mcp 2.x
(MCPServer), which speaks MCP protocol 2026-07-28 as well as the earlier versions clients may negotiate.
"""
import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Annotated, Literal

import boto3
import uvicorn
from botocore.exceptions import BotoCoreError, ClientError
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from opentelemetry import trace
from opentelemetry.instrumentation.starlette import StarletteInstrumentor
from pydantic import Field
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from . import gemini

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("nanobanana")

# One line of plain JSON per image request. CloudWatch Logs Insights reads its fields directly, and the dashboard and
# alarms in infrastructure/agentcore-target.yaml use them by name. It holds the prompt, so keep the log's expiry short.
events = logging.getLogger("nanobanana.events")
events.setLevel(logging.INFO)
events.propagate = False
_events_handler = logging.StreamHandler(sys.stdout)
_events_handler.setFormatter(logging.Formatter("%(message)s"))
events.addHandler(_events_handler)

IMAGE_BUCKET = os.environ.get("IMAGE_BUCKET", "")
# The bucket is shared by AgentCore apps; this app's role may only write under its own prefix.
IMAGE_PREFIX = os.environ.get("IMAGE_PREFIX", "images/")
URL_TTL_SECONDS = int(os.environ.get("IMAGE_URL_TTL_SECONDS", "3600"))
DEFAULT_DELIVERY = os.environ.get("DEFAULT_DELIVERY", "inline" if not IMAGE_BUCKET else "both")
MAX_REFERENCE_IMAGES = 10
# AgentCore Gateway caps a tool call at 6 MB in each direction, and base64 adds a third.
MAX_INLINE_BYTES = 4 * 1024 * 1024
# Total for one edit. Google's documented request limits vary by page; this fits the lowest (20 MB with base64).
MAX_REFERENCE_BYTES = 14 * 1024 * 1024
MIME_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
# An image ID is the S3 key without IMAGE_PREFIX. Matching it exactly keeps callers inside the prefix.
IMAGE_ID = re.compile(r"\d{4}/\d{2}/\d{2}/[0-9a-f]{32}\.(png|jpg|webp)")

mcp = MCPServer("nanobanana")

# AgentCore Runtime contract: stateless streamable HTTP on 0.0.0.0:8000/mcp. Binding to 0.0.0.0 also leaves the
# SDK's localhost-only Host header check off; the runtime only receives traffic through AgentCore.
HTTP_OPTIONS = {"host": "0.0.0.0", "stateless_http": True, "json_response": True}

Delivery = Literal["inline", "url", "both"]
ModelName = Literal["flash", "flash-lite", "pro", "nano-banana-3"]
AspectRatio = Literal[
    "1:1", "1:4", "1:8", "2:3", "3:2", "3:4", "4:1", "4:3", "4:5", "5:4", "8:1", "9:16", "16:9", "21:9"
]
Resolution = Literal["512", "1K", "2K"]


@lru_cache(maxsize=1)
def _api_key() -> str:
    """Key comes from GEMINI_API_KEY (local dev) or Secrets Manager (deployed)."""
    if key := os.environ.get("GEMINI_API_KEY"):
        return key
    arn = os.environ.get("GEMINI_SECRET_ARN")
    if not arn:
        raise ToolError("Server misconfigured: set GEMINI_SECRET_ARN or GEMINI_API_KEY")
    # Region from the ARN, so this does not depend on a default region being set in the container.
    sm = boto3.client("secretsmanager", region_name=arn.split(":")[3])
    return sm.get_secret_value(SecretId=arn)["SecretString"].strip()


@lru_cache(maxsize=1)
def _aws() -> boto3.Session:
    return boto3.Session()


@lru_cache(maxsize=1)
def _s3():
    return _aws().client("s3")


def _save_image(data: bytes, mime: str) -> str:
    """Store the image and return its ID."""
    ext = next((e for e, m in MIME_TYPES.items() if m == mime), None)
    if ext is None:
        raise ToolError(f"Gemini returned an unsupported image type: {mime}")
    image_id = f"{time.strftime('%Y/%m/%d')}/{uuid.uuid4().hex}.{ext}"
    try:
        _s3().put_object(Bucket=IMAGE_BUCKET, Key=IMAGE_PREFIX + image_id, Body=data, ContentType=mime)
    except (BotoCoreError, ClientError) as e:
        log.exception("could not store image")
        raise ToolError("The image was generated but could not be stored") from e
    return image_id


def _console_link(image_id: str) -> str:
    """Where the image is in the S3 console. Needs an AWS sign-in, unlike a presigned link, so it is safe to log."""
    return f"https://console.aws.amazon.com/s3/object/{IMAGE_BUCKET}?prefix={IMAGE_PREFIX}{image_id}"


def _trace_id() -> str:
    """ID of the trace this request belongs to, empty when the server runs without opentelemetry-instrument."""
    context = trace.get_current_span().get_span_context()
    return trace.format_trace_id(context.trace_id) if context.is_valid else ""


def _image_key(image_id: str) -> str:
    if not IMAGE_BUCKET:
        raise ToolError("Image IDs require the server to be deployed with an image bucket")
    if not IMAGE_ID.fullmatch(image_id):
        raise ToolError(f"'{image_id}' is not a valid image ID. Use the ID exactly as an earlier result gave it")
    return IMAGE_PREFIX + image_id


def _s3_image_error(image_id: str, e: Exception) -> ToolError:
    # Without s3:ListBucket, S3 answers 403 instead of 404 for a missing object.
    if isinstance(e, ClientError) and e.response["ResponseMetadata"].get("HTTPStatusCode") in (403, 404):
        return ToolError(f"Image {image_id} was not found. Stored images are deleted after a few days")
    log.error("could not read image %s: %s", image_id, e)
    return ToolError(f"Image {image_id} could not be read")


def _load_image(image_id: str) -> bytes:
    key = _image_key(image_id)
    try:
        return _s3().get_object(Bucket=IMAGE_BUCKET, Key=key)["Body"].read()
    except (BotoCoreError, ClientError) as e:
        raise _s3_image_error(image_id, e) from e


def _link_expiry(credentials, now: datetime) -> datetime:
    """A presigned link stops working at its own expiry or when the credentials that signed it expire."""
    expiry = now + timedelta(seconds=URL_TTL_SECONDS)
    # botocore has no public accessor for this. Only temporary credentials have it.
    credentials_expiry = getattr(credentials, "_expiry_time", None)
    return min(expiry, credentials_expiry) if credentials_expiry else expiry


def _link_text(image_id: str) -> str:
    now = datetime.now(timezone.utc)
    url = _s3().generate_presigned_url(
        "get_object", Params={"Bucket": IMAGE_BUCKET, "Key": _image_key(image_id)}, ExpiresIn=URL_TTL_SECONDS
    )
    expiry = _link_expiry(_aws().get_credentials(), now).astimezone(timezone.utc)
    return f"Image link (expires {expiry:%Y-%m-%d %H:%M} UTC, get_image_link makes a new one): {url}"


async def _run(
    tool: str,
    prompt: str,
    model: str,
    aspect_ratio: str | None,
    resolution: str | None,
    delivery: str,
    refs: list[tuple[bytes, str]] | None = None,
    source_image_ids: list[str] | None = None,
) -> list:
    if delivery in ("url", "both") and not IMAGE_BUCKET:
        raise ToolError("delivery='url' requires the server to be deployed with an image bucket; use 'inline'")
    api_key = _api_key()
    event = {
        "event": "image",
        "tool": tool,
        "trace_id": _trace_id(),
        "prompt": prompt,
        "model": model,
        "model_id": gemini.MODELS.get(model, model),
        "resolution": resolution or "default",
        "aspect_ratio": aspect_ratio or "default",
        "reference_images": len(refs or []),
        "source_image_ids": ", ".join(source_image_ids or []),
    }
    started = time.monotonic()
    try:
        result = await gemini.generate(
            api_key, prompt, model=model, aspect_ratio=aspect_ratio, resolution=resolution, reference_images=refs
        )
    except gemini.GeminiError as e:
        event |= {"status": "error", "gemini_ms": round((time.monotonic() - started) * 1000), "error": str(e)[:300]}
        events.info(json.dumps(event))
        raise ToolError(str(e)) from e

    event |= {
        "status": "ok",
        "gemini_ms": round((time.monotonic() - started) * 1000),
        "model_version": result.model_version,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "bytes": len(result.data),
    }
    image_id = ""
    if IMAGE_BUCKET:
        # Stored whatever the delivery, so that every result has an ID to edit or link to later.
        try:
            image_id = await asyncio.to_thread(_save_image, result.data, result.mime_type)
        except ToolError as e:
            events.info(json.dumps(event | {"status": "error", "error": str(e)}))
            raise
        event |= {"image_id": image_id, "s3_link": _console_link(image_id)}
    events.info(json.dumps(event))
    out: list = []
    inline = delivery in ("inline", "both")
    if image_id:
        out.append(f"Image ID: {image_id}")
        too_large = inline and len(result.data) > MAX_INLINE_BYTES
        if too_large:
            inline = False
            out.append("The image is too large to include in this result, so only a link is provided.")
        if too_large or delivery != "inline":
            out.append(await asyncio.to_thread(_link_text, image_id))
    if inline:
        out.append(Image(data=result.data, format=result.mime_type.split("/")[-1]))
    if result.text:
        out.append(result.text)
    return out


@mcp.tool()
async def generate_image(
    prompt: Annotated[str, Field(description="Detailed description of the image to create", min_length=1, max_length=8000)],
    model: Annotated[ModelName, Field(description="flash (default, general), nano-banana-3 (newest), pro (best text rendering/adherence), flash-lite (fast/cheap, 1K only)")] = "flash",
    aspect_ratio: Annotated[AspectRatio | None, Field(description="e.g. 16:9, 1:1, 9:16")] = None,
    resolution: Annotated[Resolution | None, Field(description="1K (default when omitted), 2K for more detail, or 512 (flash only). flash-lite only supports 1K")] = None,
    delivery: Annotated[Delivery | None, Field(description="inline = image bytes in the result (large images fall back to a link); url = temporary download link; both")] = None,
) -> list:
    """Generate an image from a text prompt with Google Nano Banana (Gemini image models).

    The result includes an image ID. Pass it to edit_image to change the image, or to get_image_link for a new link.
    """
    return await _run("generate_image", prompt, model, aspect_ratio, resolution, delivery or DEFAULT_DELIVERY)


@mcp.tool()
async def edit_image(
    prompt: Annotated[str, Field(description="Instruction for the edit, e.g. 'make the shirt navy blue'", min_length=1, max_length=8000)],
    image_ids: Annotated[list[str] | None, Field(description="IDs of images from earlier generate_image or edit_image results. Preferred over images_base64")] = None,
    images_base64: Annotated[list[str] | None, Field(description="Base64-encoded images (PNG/JPEG/WEBP) that were not made by this server, 4 MB in total")] = None,
    model: ModelName = "flash",
    aspect_ratio: AspectRatio | None = None,
    resolution: Resolution | None = None,
    delivery: Delivery | None = None,
) -> list:
    """Edit or combine existing images using a text instruction (Nano Banana). Needs image_ids, images_base64 or both."""
    image_ids, images_base64 = image_ids or [], images_base64 or []
    if not 1 <= len(image_ids) + len(images_base64) <= MAX_REFERENCE_IMAGES:
        raise ToolError(f"Provide 1 to {MAX_REFERENCE_IMAGES} images through image_ids and images_base64")
    uploads: list[bytes] = []
    for i, b64 in enumerate(images_base64):
        try:
            uploads.append(base64.b64decode(b64.split(",", 1)[-1], validate=True))
        except Exception:
            raise ToolError(f"images_base64[{i}] is not valid base64")
    if sum(map(len, uploads)) > MAX_INLINE_BYTES:
        raise ToolError(f"images_base64 exceeds {MAX_INLINE_BYTES // (1024 * 1024)} MB in total")
    stored = await asyncio.gather(*(asyncio.to_thread(_load_image, image_id) for image_id in image_ids))
    images = [*stored, *uploads]
    if sum(map(len, images)) > MAX_REFERENCE_BYTES:
        raise ToolError(f"The source images exceed {MAX_REFERENCE_BYTES // (1024 * 1024)} MB in total; use fewer")
    refs = [(raw, _sniff_mime(raw)) for raw in images]
    return await _run("edit_image", prompt, model, aspect_ratio, resolution, delivery or DEFAULT_DELIVERY, refs, image_ids)


@mcp.tool()
async def get_image_link(
    image_id: Annotated[str, Field(description="Image ID from an earlier generate_image or edit_image result")],
) -> str:
    """Get a new temporary download link for an image made earlier, for example when its last link has expired."""
    key = _image_key(image_id)
    try:
        await asyncio.to_thread(_s3().head_object, Bucket=IMAGE_BUCKET, Key=key)
    except (BotoCoreError, ClientError) as e:
        raise _s3_image_error(image_id, e) from e
    return await asyncio.to_thread(_link_text, image_id)


def _sniff_mime(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG"):
        return "image/png"
    if raw.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    raise ToolError("Unsupported image format; use PNG, JPEG or WEBP")


@mcp.custom_route("/ping", methods=["GET"])
async def ping(_: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


def create_app():
    app = mcp.streamable_http_app(**HTTP_OPTIONS)
    # opentelemetry-instrument misses this app, because the MCP SDK is imported before it hooks Starlette. Without this,
    # requests start a trace of their own instead of joining the gateway's. Does nothing when tracing is off.
    StarletteInstrumentor.instrument_app(app)
    return app


if __name__ == "__main__":
    uvicorn.run(create_app(), host=HTTP_OPTIONS["host"], port=8000)
