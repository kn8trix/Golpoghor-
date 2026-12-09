"""Security utilities for Golpoghor."""

import math
import re
from urllib.parse import urlparse, parse_qs

# Video containers that are accepted for upload.
VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".wmv", ".flv",
    ".mpg", ".mpeg", ".vob", ".ts", ".mts", ".m2ts", ".3gp", ".3g2",
    ".ogv", ".ogm",
}

# Audio containers that are accepted for upload.
AUDIO_EXTENSIONS = {
    ".mp3", ".m4a", ".aac", ".flac", ".wav", ".aiff", ".aif",
    ".ogg", ".oga", ".opus", ".mka",
}

ALLOWED_UPLOAD_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS

# Allowed video URL path extensions (whitelist approach)
ALLOWED_VIDEO_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS | {
    ".m3u8", ".mpd", ".m4s",
}

# YouTube hostnames
_YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com",
    "youtu.be", "www.youtu.be",
}

_SRT_TIMING_LINE = re.compile(
    r"^(\s*)(\d{2}:\d{2}:\d{2},\d{3})(\s+-->\s+)(\d{2}:\d{2}:\d{2},\d{3})(.*)$"
)
_VTT_TIMING_LINE = re.compile(
    r"^\s*(?:\d{2}:)?\d{2}:\d{2}\.\d{3}\s+-->\s+"
    r"(?:\d{2}:)?\d{2}:\d{2}\.\d{3}(?:\s+.*)?$"
)
_VTT_HEADER = re.compile(r"^WEBVTT(?:[ \t].*)?$")

_YT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")

# Room code: exactly 6 uppercase alphanumeric characters
ROOM_CODE_PATTERN = re.compile(r"^[A-Z0-9]{6}$")


def sanitize_text(text, max_length: int = 500) -> str:
    """Validate text: ensure string type, strip whitespace, limit length."""
    if not isinstance(text, str):
        return ""
    return text.strip()[:max_length]


def convert_subtitle_to_vtt(content: bytes, extension: str) -> str | None:
    """Validate WebVTT or convert a well-formed SRT timing track to WebVTT."""
    try:
        text = content.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return None

    if not text.strip() or "\x00" in text:
        return None
    lines = text.splitlines()
    if extension.lower() == ".vtt":
        if not lines or not _VTT_HEADER.fullmatch(lines[0].strip()):
            return None
        timing_lines = [line for line in lines if "-->" in line]
        if not timing_lines or any(not _VTT_TIMING_LINE.fullmatch(line) for line in timing_lines):
            return None
        return text.rstrip() + "\n"

    if extension.lower() != ".srt":
        return None

    converted = []
    timing_count = 0
    for line in lines:
        if "-->" not in line:
            converted.append(line)
            continue
        match = _SRT_TIMING_LINE.fullmatch(line)
        if not match:
            return None
        converted.append(
            match.group(1)
            + match.group(2).replace(",", ".")
            + match.group(3)
            + match.group(4).replace(",", ".")
            + match.group(5)
        )
        timing_count += 1

    if not timing_count:
        return None
    return "WEBVTT\n\n" + "\n".join(converted).strip() + "\n"


def validate_room_code(code: str) -> str | None:
    """Validate and normalize room code. Returns uppercase code or None."""
    if not isinstance(code, str):
        return None
    code = code.strip().upper()
    if ROOM_CODE_PATTERN.match(code):
        return code
    return None


def extract_youtube_id(url: str) -> str | None:
    """Extract YouTube video ID from a URL. Returns None if not a YouTube URL."""
    if not url or not isinstance(url, str):
        return None
    url = url.strip()
    try:
        parsed = urlparse(url)
    except Exception:
        return None

    if parsed.scheme not in ("http", "https"):
        return None

    host = (parsed.hostname or "").lower()
    if host not in _YOUTUBE_HOSTS:
        return None

    # youtu.be/VIDEO_ID
    if host in ("youtu.be", "www.youtu.be"):
        vid = parsed.path.lstrip("/").split("/")[0]
        if _YT_ID_PATTERN.match(vid):
            return vid
        return None

    # youtube.com/watch?v=VIDEO_ID
    if parsed.path in ("/watch", "/watch/"):
        qs = parse_qs(parsed.query)
        vid = qs.get("v", [""])[0]
        if _YT_ID_PATTERN.match(vid):
            return vid
        return None

    # youtube.com/embed/VIDEO_ID or /v/VIDEO_ID or /shorts/VIDEO_ID
    for prefix in ("/embed/", "/v/", "/shorts/"):
        if parsed.path.startswith(prefix):
            vid = parsed.path[len(prefix):].split("/")[0].split("?")[0]
            if _YT_ID_PATTERN.match(vid):
                return vid

    return None


def validate_video_url(url: str) -> bool:
    """Check that a URL points to a video resource or a YouTube video."""
    if not url or not isinstance(url, str):
        return False
    url = url.strip()

    # Allow our own uploaded media paths
    if url.startswith("/media/"):
        return True

    # Allow YouTube URLs
    if extract_youtube_id(url) is not None:
        return True

    try:
        parsed = urlparse(url)
    except Exception:
        return False

    if parsed.scheme not in ("http", "https"):
        return False

    if not parsed.hostname:
        return False

    # Strip query string / fragment — only check the path
    path_lower = parsed.path.lower().rstrip("/")

    # Must end with a recognized video extension
    if not any(path_lower.endswith(ext) for ext in ALLOWED_VIDEO_EXTENSIONS):
        return False

    return True


def validate_image_url(url: str) -> str:
    """Validate profile image URL. Returns URL if HTTPS, else empty string."""
    if not url or not isinstance(url, str):
        return ""
    url = url.strip()
    try:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return ""
        return url
    except Exception:
        return ""


# ISO base media file format (.mp4/.mov/.m4a/...). These may legally be
# preceded by other boxes such as `free`, `skip`, `wide`, `uuid` or `moov`,
# so the ftyp box is not always at byte 4.
_ISOBMFF_EXTENSIONS = {".mp4", ".m4v", ".m4a", ".mov", ".3gp", ".3g2"}
_ISOBMFF_PROOF_BOXES = {b"ftyp", b"moov"}
_ISOBMFF_NAVIGABLE_BOXES = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"uuid"}

_EBML_EXTENSIONS = {".webm", ".mkv"}
_RIFF_EXTENSIONS = {".avi": b"AVI ", ".wav": b"WAVE"}
_OGG_EXTENSIONS = {".ogg", ".oga", ".ogv", ".ogm", ".opus"}
_MPEG_PS_EXTENSIONS = {".mpg", ".mpeg", ".vob"}
_TS_EXTENSIONS = {".ts", ".mts", ".m2ts"}


def _looks_like_isobmff(header: bytes) -> bool:
    """Walk the leading ISO-BMFF boxes looking for a known one."""
    limit = min(len(header), 4096)
    offset = 0
    for _ in range(12):
        if offset + 8 > limit:
            return False
        size = int.from_bytes(header[offset:offset + 4], "big")
        box = header[offset + 4:offset + 8]
        if box == b"ftyp":
            return True
        header_size = 8
        if size == 1:  # 64-bit extended size follows the box type
            if offset + 16 > limit:
                return False
            size = int.from_bytes(header[offset + 8:offset + 16], "big")
            header_size = 16
        if box in _ISOBMFF_PROOF_BOXES:
            return True
        if box not in _ISOBMFF_NAVIGABLE_BOXES:
            return False
        if size < header_size or size == 0:
            return False
        offset += size
    return False


def validate_magic_bytes(header: bytes, extension: str) -> bool:
    """Check that the file's leading bytes match the container for *extension*."""
    if not header or len(header) < 12:
        return False

    ext = extension.lower()

    if ext in _ISOBMFF_EXTENSIONS:
        return _looks_like_isobmff(header)

    if ext in _EBML_EXTENSIONS:
        return header[:4] == b"\x1a\x45\xdf\xa3"

    if ext in _RIFF_EXTENSIONS:
        marker = _RIFF_EXTENSIONS[ext]
        return header[:4] == b"RIFF" and header[8:12] == marker

    if ext in _OGG_EXTENSIONS:
        return header[:4] == b"OggS"

    if ext == ".flac":
        return header[:4] == b"fLaC"

    if ext == ".flv":
        return header[:3] == b"FLV"

    if ext in _TS_EXTENSIONS:
        # MPEG-TS packets start with 0x47 every 188 (or 192 for M2TS) bytes.
        if header[0] != 0x47:
            return False
        return len(header) < 189 or header[188] == 0x47 or header[192] == 0x47

    if ext in _MPEG_PS_EXTENSIONS:
        return header[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")

    if ext in (".wmv",):
        return header[:16] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c"

    if ext == ".mp3":
        return header[:3] == b"ID3" or (header[0] == 0xFF and header[1] & 0xE0 == 0xE0)

    if ext == ".aac":
        return header[0] == 0xFF and header[1] & 0xF6 == 0xF0

    if ext in (".aiff", ".aif"):
        return header[:4] == b"FORM" and header[8:12] in (b"AIFF", b"AIFC")

    if ext == ".mka":
        return header[:4] == b"\x1a\x45\xdf\xa3"

    return False


def detect_media_format(header: bytes) -> str | None:
    """Detect the actual media format from magic bytes.

    Returns the file extension (without dot) of the detected format,
    or None if the header does not match any known video/audio format.
    """
    if not header or len(header) < 12:
        return None

    # ISO-BMFF: .mp4, .m4v, .m4a, .mov, .3gp, .3g2
    if _looks_like_isobmff(header):
        return "mp4"  # closest match; containers are interchangeable for playback

    # EBML/Matroska: .webm, .mkv, .mka
    if header[:4] == b"\x1a\x45\xdf\xa3":
        # Distinguish Matroska variants by looking at the segment ID or content
        return "mkv"

    # RIFF: .avi (AVI ), .wav (WAVE)
    if header[:4] == b"RIFF" and len(header) >= 12:
        fourcc = header[8:12]
        if fourcc == b"AVI ":
            return "avi"
        if fourcc == b"WAVE":
            return "wav"

    # OGG: .ogg, .oga, .ogv, .ogm, .opus
    if header[:4] == b"OggS":
        return "ogg"

    # FLAC
    if header[:4] == b"fLaC":
        return "flac"

    # FLV
    if header[:3] == b"FLV":
        return "flv"

    # MPEG-TS: .ts, .mts, .m2ts
    if header[0] == 0x47:
        return "ts"

    # MPEG-PS: .mpg, .mpeg, .vob
    if header[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return "mpg"

    # WMV/ASF
    if header[:16] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c":
        return "wmv"

    # MP3 (ID3 or MPEG sync)
    if header[:3] == b"ID3" or (header[0] == 0xFF and header[1] & 0xE0 == 0xE0):
        return "mp3"

    # AAC (ADTS)
    if header[0] == 0xFF and header[1] & 0xF6 == 0xF0:
        return "aac"

    # AIFF/AIFC
    if header[:4] == b"FORM" and len(header) >= 12 and header[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"

    return None


def validate_playback_rate(rate) -> float:
    """Clamp playback rate to safe range [0.25, 4.0]."""
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        return 1.0
    if math.isnan(rate) or math.isinf(rate):
        return 1.0
    return max(0.25, min(4.0, rate))


def validate_current_time(t) -> float:
    """Ensure current_time is a non-negative finite number."""
    try:
        t = float(t)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(t) or math.isinf(t):
        return 0.0
    return max(0.0, t)
