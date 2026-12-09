"""API routes for room and media management."""

import os
import logging
import secrets
import time
import uuid
from pathlib import Path

import aiofiles
import httpx
from fastapi import APIRouter, HTTPException, Request, UploadFile, File, Form, Header
from pydantic import BaseModel

from app.config import MEDIA_DIR, MAX_UPLOAD_SIZE, GIPHY_API_KEY
from app.rooms import room_manager
from app.auth import get_current_user
from app.security import (
    ALLOWED_UPLOAD_EXTENSIONS,
    detect_media_format,
    sanitize_text,
    validate_room_code,
    validate_video_url,
    validate_magic_bytes,
    convert_subtitle_to_vtt,
)
from app.transcode import start_transcode, get_job

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)
MAX_SUBTITLE_SIZE = 1024 * 1024
MAX_SUBTITLE_TRACKS = 10


def _require_auth(request: Request) -> dict:
    user = get_current_user(request)
    if not user:
        raise HTTPException(401, "Not authenticated")
    return user


def _require_room_host(room, host_token: str) -> None:
    if (
        not room.host_id
        or room.host_id not in room.connections
        or not host_token.isascii()
        or not secrets.compare_digest(room.host_action_token, host_token)
    ):
        raise HTTPException(403, "Only the current host can perform this action")


def _resolve_upload_extension(header: bytes, extension: str) -> str | None:
    if validate_magic_bytes(header, extension):
        return extension
    detected = detect_media_format(header)
    if detected and f".{detected}" in ALLOWED_UPLOAD_EXTENSIONS:
        return f".{detected}"
    return None


# --------------- Rate limiter for room-code lookups ---------------

_JOIN_RATE: dict[str, float] = {}  # IP -> last request timestamp
_JOIN_INTERVAL = 2.0  # seconds between allowed requests


def _check_join_rate(request: Request):
    """Enforce 1 request per 2 seconds per IP on room-code lookups."""
    ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    last = _JOIN_RATE.get(ip, 0.0)
    if now - last < _JOIN_INTERVAL:
        wait = round(_JOIN_INTERVAL - (now - last), 1)
        raise HTTPException(429, f"Too many requests. Try again in {wait}s.")
    _JOIN_RATE[ip] = now


# --------------- Schemas ---------------

class CreateRoomRequest(BaseModel):
    name: str
    video_url: str = ""
    video_type: str = "url"  # "url" | "file"
    is_private: bool = False


class RoomResponse(BaseModel):
    code: str
    name: str
    viewers: int
    video_url: str
    video_type: str
    is_playing: bool
    current_time: float


# --------------- Room Endpoints ---------------

@router.post("/rooms", response_model=RoomResponse)
async def create_room(request: Request, body: CreateRoomRequest):
    _require_auth(request)
    name = sanitize_text(body.name, 20)
    if not name:
        raise HTTPException(400, "Room name is required")

    video_url = body.video_url.strip()
    video_type = body.video_type if body.video_type in ("url", "file") else "url"

    if video_url and video_type == "url":
        if not validate_video_url(video_url):
            raise HTTPException(400, "Invalid video URL. Only http/https URLs to video files are allowed.")

    room = room_manager.create_room(name, video_url, video_type, is_private=body.is_private)
    return RoomResponse(
        code=room.code,
        name=room.name,
        viewers=room.viewer_count,
        video_url=room.state.video_url,
        video_type=room.state.video_type,
        is_playing=room.state.is_playing,
        current_time=room.state.current_time,
    )


@router.get("/rooms")
async def list_rooms(request: Request):
    _require_auth(request)
    return room_manager.list_rooms()


@router.get("/rooms/{code}", response_model=RoomResponse)
async def get_room(request: Request, code: str):
    _require_auth(request)
    validated_code = validate_room_code(code)
    if not validated_code:
        raise HTTPException(400, "Invalid room code format")
    room = room_manager.get_room(validated_code)
    if not room:
        raise HTTPException(404, "Room not found")
    return RoomResponse(
        code=room.code,
        name=room.name,
        viewers=room.viewer_count,
        video_url=room.state.video_url,
        video_type=room.state.video_type,
        is_playing=room.state.is_playing,
        # Project the elapsed playback time so polling clients stay in sync.
        current_time=room.state.authoritative_time(),
    )


@router.get("/rooms/{code}/check")
async def check_room(request: Request, code: str):
    """Rate-limited room existence check used by the join form."""
    _require_auth(request)
    _check_join_rate(request)
    validated_code = validate_room_code(code)
    if not validated_code:
        raise HTTPException(400, "Invalid room code format")
    room = room_manager.get_room(validated_code)
    if not room:
        raise HTTPException(404, "Room not found")
    return {"code": room.code, "name": room.name}


# --------------- Giphy GIF Search Proxy ---------------


@router.get("/giphy/search")
async def giphy_search(request: Request, q: str = "", limit: int = 20):
    """Proxy Giphy GIF search so the API key stays server-side."""
    _require_auth(request)
    if not GIPHY_API_KEY:
        raise HTTPException(503, "GIF search is not configured")
    q = q.strip()[:100]
    if not q:
        raise HTTPException(400, "Missing search query")
    limit = max(1, min(limit, 30))
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(
            "https://api.giphy.com/v1/gifs/search",
            params={
                "q": q,
                "api_key": GIPHY_API_KEY,
                "limit": limit,
                "rating": "pg-13",
            },
        )
        if resp.status_code != 200:
            raise HTTPException(502, "Giphy API error")
        data = resp.json()
    results = []
    for item in data.get("data", []):
        images = item.get("images", {})
        preview = images.get("fixed_width_small", {}).get("url", "")
        full = images.get("fixed_width", {}).get("url", "") or preview
        if preview and full:
            results.append({"preview": preview, "url": full})
    return {"results": results}


# --------------- Media Upload ---------------

@router.post("/upload")
async def upload_video(
    request: Request,
    room_code: str = Form(...),
    file: UploadFile = File(...),
    host_token: str = Header(..., alias="X-Host-Action-Token"),
):
    upload_started = time.monotonic()
    _require_auth(request)

    validated_code = validate_room_code(room_code)
    if not validated_code:
        raise HTTPException(400, "Invalid room code format")
    room = room_manager.get_room(validated_code)
    if not room:
        raise HTTPException(404, "Room not found")
    _require_room_host(room, host_token)

    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(
            400,
            f"File type '{ext}' not allowed. Accepted: {', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS))}",
        )

    # Read first 64 KB and validate magic bytes
    first_chunk = await file.read(1024 * 64)

    # Check that the file content matches the claimed extension
    if not validate_magic_bytes(first_chunk, ext):
        # Extension doesn't match — detect the actual format from magic bytes
        detected = detect_media_format(first_chunk)
        if not detected or f".{detected}" not in ALLOWED_UPLOAD_EXTENSIONS:
            raise HTTPException(
                400,
                "File content does not match its extension. Upload a valid video or audio file.",
            )
        # The file is a valid media format but with a wrong extension.
        # Use the detected extension so playback and transcoding work correctly.
        ext = f".{detected}"

    safe_name = f"{uuid.uuid4().hex}{ext}"
    dest = MEDIA_DIR / safe_name
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)

    total_size = len(first_chunk)
    oversized = False
    async with aiofiles.open(dest, "wb") as out:
        await out.write(first_chunk)
        while chunk := await file.read(1024 * 1024):
            total_size += len(chunk)
            if total_size > MAX_UPLOAD_SIZE:
                oversized = True
                break
            await out.write(chunk)

    if oversized:
        dest.unlink(missing_ok=True)
        raise HTTPException(413, f"File too large. Maximum size is {MAX_UPLOAD_SIZE // (1024 ** 3)} GB.")

    if room_manager.get_room(validated_code) is not room:
        dest.unlink(missing_ok=True)
        raise HTTPException(404, "Room expired during upload")
    try:
        _require_room_host(room, host_token)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise

    log.info(
        "media upload stored room=%s file=%s bytes=%s storage_seconds=%.3f",
        validated_code, safe_name, total_size, time.monotonic() - upload_started,
    )

    video_url = f"/media/{safe_name}"
    room.state.video_url = video_url
    room.state.video_type = "file"
    room.state.hls_url = ""  # Reset until transcoding finishes
    room.state.subtitle_tracks = []
    room.state.is_playing = False
    room.state.current_time = 0.0
    room.state.last_update = time.time()
    await room_manager.broadcast(validated_code, {
        "type": "video_change",
        "video_url": video_url,
        "video_type": "file",
        "subtitle_tracks": [],
        "user_id": room.host_id,
    }, exclude_user=room.host_id)

    # Kick off background HLS transcoding
    start_transcode(safe_name, validated_code, notify=_on_hls_ready)

    return {"video_url": video_url, "filename": safe_name}


async def _on_hls_ready(
    hls_url: str,
    room_code: str,
    filename: str,
    embedded_tracks: list[dict[str, str]],
):
    """Called when HLS transcoding completes — update room and notify clients."""
    room = room_manager.get_room(room_code)
    if not room or room.state.video_url != f"/media/{filename}" or room.state.video_type != "file":
        return
    room.state.hls_url = hls_url
    sidecar_tracks = [track for track in room.state.subtitle_tracks if track.get("kind") == "sidecar"]
    room.state.subtitle_tracks = sidecar_tracks + embedded_tracks
    await room_manager.broadcast(room_code, {
        "type": "hls_ready",
        "hls_url": hls_url,
        "subtitle_tracks": room.state.subtitle_tracks,
    })


@router.post("/subtitles")
async def upload_subtitles(
    request: Request,
    room_code: str,
    filename: str,
    host_token: str = Header(..., alias="X-Host-Action-Token"),
):
    _require_auth(request)

    validated_code = validate_room_code(room_code)
    if not validated_code:
        raise HTTPException(400, "Invalid room code format")
    room = room_manager.get_room(validated_code)
    if not room:
        raise HTTPException(404, "Room not found")
    _require_room_host(room, host_token)
    if room.state.video_type != "file" or not room.state.video_url:
        raise HTTPException(409, "Subtitles can only be added to an uploaded video")
    video_url = room.state.video_url

    extension = Path(filename).suffix.lower()
    if extension not in {".vtt", ".srt"}:
        raise HTTPException(400, "Subtitle files must be .vtt or .srt")
    content_length = request.headers.get("content-length", "")
    if content_length.isdecimal() and int(content_length) > MAX_SUBTITLE_SIZE:
        raise HTTPException(413, "Subtitle file exceeds the 1 MB limit")
    content = bytearray()
    async for chunk in request.stream():
        content.extend(chunk)
        if len(content) > MAX_SUBTITLE_SIZE:
            raise HTTPException(413, "Subtitle file exceeds the 1 MB limit")
    vtt_content = convert_subtitle_to_vtt(bytes(content), extension)
    if vtt_content is None:
        raise HTTPException(400, "Subtitle file is invalid or could not be decoded as UTF-8")
    if room_manager.get_room(validated_code) is not room or room.state.video_url != video_url:
        raise HTTPException(409, "Video changed while subtitles were uploading")
    _require_room_host(room, host_token)
    if sum(track.get("kind") == "sidecar" for track in room.state.subtitle_tracks) >= MAX_SUBTITLE_TRACKS:
        raise HTTPException(413, "A room can have at most 10 uploaded subtitle tracks")

    subtitle_dir = MEDIA_DIR / "subtitles"
    subtitle_dir.mkdir(parents=True, exist_ok=True)
    safe_name = f"{uuid.uuid4().hex}.vtt"
    async with aiofiles.open(subtitle_dir / safe_name, "w", encoding="utf-8") as out:
        await out.write(vtt_content)

    track = {
        "id": safe_name,
        "label": sanitize_text(Path(filename).stem, 80) or "Subtitles",
        "language": "und",
        "src": f"/media/subtitles/{safe_name}",
        "kind": "sidecar",
    }
    room.state.subtitle_tracks.append(track)
    await room_manager.broadcast(validated_code, {
        "type": "subtitle_tracks",
        "subtitle_tracks": room.state.subtitle_tracks,
    })
    return {"track": track}


@router.post("/upload-stream")
async def upload_video_stream(
    request: Request,
    room_code: str,
    filename: str,
    host_token: str = Header(..., alias="X-Host-Action-Token"),
):
    """Stream a room upload directly to media storage without multipart temp-spooling."""
    upload_started = time.monotonic()
    _require_auth(request)

    validated_code = validate_room_code(room_code)
    if not validated_code:
        raise HTTPException(400, "Invalid room code format")
    room = room_manager.get_room(validated_code)
    if not room:
        raise HTTPException(404, "Room not found")
    _require_room_host(room, host_token)

    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(400, "Unsupported video or audio file type")
    content_length = request.headers.get("content-length", "")
    if content_length.isdecimal() and int(content_length) > MAX_UPLOAD_SIZE:
        raise HTTPException(413, f"File too large. Maximum size is {MAX_UPLOAD_SIZE // (1024 ** 3)} GB.")

    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    file_id = uuid.uuid4().hex
    temp_path = MEDIA_DIR / f".{file_id}.uploading"
    total_size = 0
    header = bytearray()
    actual_extension = ""
    try:
        async with aiofiles.open(temp_path, "wb") as out:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total_size += len(chunk)
                if total_size > MAX_UPLOAD_SIZE:
                    raise HTTPException(
                        413,
                        f"File too large. Maximum size is {MAX_UPLOAD_SIZE // (1024 ** 3)} GB.",
                    )
                if len(header) < 64 * 1024:
                    header.extend(chunk[:64 * 1024 - len(header)])
                    if len(header) == 64 * 1024:
                        actual_extension = _resolve_upload_extension(bytes(header), extension) or ""
                        if not actual_extension:
                            raise HTTPException(400, "File content does not match a supported media format")
                await out.write(chunk)

        if not actual_extension:
            actual_extension = _resolve_upload_extension(bytes(header), extension) or ""
        if not actual_extension:
            raise HTTPException(400, "File content does not match a supported media format")
        if room_manager.get_room(validated_code) is not room:
            raise HTTPException(404, "Room expired during upload")
        _require_room_host(room, host_token)

        safe_name = f"{file_id}{actual_extension}"
        dest = MEDIA_DIR / safe_name
        os.replace(temp_path, dest)
    finally:
        temp_path.unlink(missing_ok=True)

    video_url = f"/media/{safe_name}"
    room.state.video_url = video_url
    room.state.video_type = "file"
    room.state.hls_url = ""
    room.state.subtitle_tracks = []
    room.state.is_playing = False
    room.state.current_time = 0.0
    room.state.last_update = time.time()
    await room_manager.broadcast(validated_code, {
        "type": "video_change",
        "video_url": video_url,
        "video_type": "file",
        "subtitle_tracks": [],
        "user_id": room.host_id,
    }, exclude_user=room.host_id)
    start_transcode(safe_name, validated_code, notify=_on_hls_ready)
    log.info(
        "streamed media upload room=%s file=%s bytes=%s elapsed_seconds=%.3f",
        validated_code, safe_name, total_size, time.monotonic() - upload_started,
    )
    return {"video_url": video_url, "filename": safe_name}


@router.get("/transcode/{filename}")
async def transcode_status(request: Request, filename: str):
    """Check transcoding progress for an uploaded file."""
    _require_auth(request)
    job = get_job(filename)
    if not job:
        return {"status": "none"}
    return job
