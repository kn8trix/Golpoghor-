"""HLS adaptive-bitrate transcoding pipeline for Golpoghor."""

import asyncio
import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Optional, Callable, Awaitable

from app.config import MEDIA_DIR

log = logging.getLogger(__name__)

# Quality presets — only levels ≤ source resolution are encoded
QUALITY_PRESETS = [
    {"name": "360p",  "height": 360,  "vbitrate": "800k",  "abitrate": "96k",  "bandwidth": 896000},
    {"name": "480p",  "height": 480,  "vbitrate": "1400k", "abitrate": "128k", "bandwidth": 1528000},
    {"name": "720p",  "height": 720,  "vbitrate": "2800k", "abitrate": "128k", "bandwidth": 2928000},
    {"name": "1080p", "height": 1080, "vbitrate": "5000k", "abitrate": "192k", "bandwidth": 5192000},
]

# HLS segment length; kept short so playback can start and buffer in small chunks.
HLS_SEGMENT_SECONDS = 2
AUDIO_HLS_SEGMENT_SECONDS = 4
FASTSTART_EXTENSIONS = {".mp4", ".m4v", ".mov"}

# Active transcoding jobs: filename -> status dict
_jobs: dict[str, dict] = {}
# Keep task references alive so they aren't garbage-collected
_tasks: dict[str, asyncio.Task] = {}


_filter_cache: dict[str, bool] = {}


async def _has_filter(name: str) -> bool:
    """Return True when the local FFmpeg build provides *name* (result is cached)."""
    if name in _filter_cache:
        return _filter_cache[name]
    available = False
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-filters",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode == 0:
            for line in stdout.decode(errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1] == name:
                    available = True
                    break
    except Exception:
        available = False
    _filter_cache[name] = available
    return available


def _bitrate_bps(vbitrate: str) -> int:
    """Convert a preset bitrate such as '2800k' to bits per second."""
    value = vbitrate.strip().lower()
    multiplier = 1000
    if value.endswith("k"):
        value = value[:-1]
    elif value.endswith("m"):
        value, multiplier = value[:-1], 1_000_000
    try:
        return int(float(value) * multiplier)
    except ValueError:
        return 0


def _needs_tonemap(info: dict) -> bool:
    """True for HDR / wide-gamut / 10-bit sources that must be converted to SDR."""
    transfer = str(info.get("color_transfer", ""))
    primaries = str(info.get("color_primaries", ""))
    pix_fmt = str(info.get("pix_fmt", ""))
    return (
        transfer in ("smpte2084", "arib-std-b67")
        or primaries == "bt2020"
        or "10" in pix_fmt
        or "12" in pix_fmt
    )


def _video_filter(height: int, tonemap: bool, can_tonemap: bool) -> str:
    """Build the per-rendition filter chain, always ending in 8-bit 4:2:0."""
    scale = f"scale=-2:{height}:flags=bicubic"
    if tonemap and can_tonemap:
        return (
            "zscale=t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,"
            "tonemap=tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,"
            f"format=yuv420p,{scale}"
        )
    return f"{scale},format=yuv420p"


def _mp4_moov_is_front(path: Path) -> bool:
    """True when the MP4 `moov` atom precedes `mdat`, i.e. playback can start
    before the whole file has been fetched. Unreadable files are treated as fine.
    """
    try:
        total = path.stat().st_size
        with path.open("rb") as f:
            offset = 0
            while offset + 8 <= total:
                header = f.read(8)
                if len(header) < 8:
                    return True
                box_size = int.from_bytes(header[:4], "big")
                box_type = header[4:8]
                if box_size == 1:
                    large = f.read(8)
                    if len(large) < 8:
                        return True
                    box_size = int.from_bytes(large, "big")
                if box_type == b"moov":
                    return True
                if box_type == b"mdat":
                    return False
                if box_size < 8:
                    return True
                offset += box_size
                f.seek(offset)
    except OSError:
        return True
    return True


async def _ensure_faststart(source: Path, filename: str) -> None:
    """Remux MP4/MOV uploads whose `moov` atom sits at the end into a
    `-movflags +faststart` layout so seeking/initial buffering start immediately.
    Best-effort: failures leave the original file untouched.
    """
    if source.suffix.lower() not in FASTSTART_EXTENSIONS:
        return
    if _mp4_moov_is_front(source):
        return
    temp = source.with_name(f".{source.stem}.faststart{source.suffix}")
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", str(source), "-c", "copy", "-movflags", "+faststart", str(temp),
    ]
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or not temp.is_file() or temp.stat().st_size == 0:
            log.warning(
                "faststart remux failed for %s: %s",
                filename, stderr.decode(errors="replace")[-300:],
            )
            return
        os.replace(temp, source)
        log.info(
            "Remuxed %s for faststart elapsed_seconds=%.3f",
            filename, time.monotonic() - started,
        )
    except FileNotFoundError:
        return
    except Exception as e:
        log.warning("faststart remux error for %s: %s", filename, e)
    finally:
        temp.unlink(missing_ok=True)


async def _probe(path: Path) -> Optional[dict]:
    """Return {width, height, has_audio} via ffprobe, or None on failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0:
            return None
        data = json.loads(stdout)
        info = {
            "width": 0,
            "height": 0,
            "has_audio": False,
            "subtitle_streams": [],
            "pix_fmt": "",
            "color_transfer": "",
            "color_primaries": "",
            "color_space": "",
            "fps": 0.0,
        }
        for s in data.get("streams", []):
            if s.get("codec_type") == "video" and info["height"] == 0:
                info["width"] = int(s.get("width", 0))
                info["height"] = int(s.get("height", 0))
                info["pix_fmt"] = str(s.get("pix_fmt", ""))
                info["color_transfer"] = str(s.get("color_transfer", ""))
                info["color_primaries"] = str(s.get("color_primaries", ""))
                info["color_space"] = str(s.get("color_space", ""))
                rate = str(s.get("r_frame_rate", "")) or str(s.get("avg_frame_rate", ""))
                if "/" in rate:
                    num, den = rate.split("/", 1)
                    try:
                        info["fps"] = float(num) / float(den) if float(den) else 0.0
                    except (TypeError, ValueError, ZeroDivisionError):
                        info["fps"] = 0.0
            elif s.get("codec_type") == "audio":
                info["has_audio"] = True
            elif s.get("codec_type") == "subtitle":
                tags = s.get("tags", {})
                info["subtitle_streams"].append({
                    "index": int(s.get("index", -1)),
                    "codec": str(s.get("codec_name", "")),
                    "language": str(tags.get("language", "und")),
                    "title": str(tags.get("title", "")),
                })
        return info
    except FileNotFoundError:
        log.error("ffprobe not found — install FFmpeg to enable HLS transcoding")
        return None
    except Exception as e:
        log.error("ffprobe error: %s", e)
        return None


def get_job(filename: str) -> Optional[dict]:
    """Return current transcoding status for *filename*, or None."""
    return _jobs.get(filename)


def cancel_job(filename: str):
    """Cancel a running transcode task if one exists."""
    task = _tasks.pop(filename, None)
    if task and not task.done():
        task.cancel()
    _jobs.pop(filename, None)


def start_transcode(
    filename: str,
    room_code: str,
    notify: Optional[Callable[[str, str, str, list[dict[str, str]]], Awaitable[None]]] = None,
):
    """Fire-and-forget HLS transcoding for *filename*.

    *notify(hls_url, room_code, filename, subtitle_tracks)* is awaited when transcoding finishes.
    """
    # Cancel any previous job for this file
    cancel_job(filename)
    task = asyncio.create_task(_transcode(filename, room_code, notify))
    _tasks[filename] = task


async def _transcode_audio(
    source: Path,
    hls_dir: Path,
    filename: str,
) -> Optional[str]:
    """Transcode an audio-only file to a single HLS rendition."""
    if hls_dir.exists():
        shutil.rmtree(hls_dir, ignore_errors=True)
    hls_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        "ffmpeg", "-hide_banner", "-y",
        "-i", str(source),
        "-vn",
        "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000",
        "-f", "hls",
        "-hls_time", str(AUDIO_HLS_SEGMENT_SECONDS),
        "-hls_playlist_type", "vod",
        "-hls_flags", "independent_segments",
        "-hls_segment_filename", str(hls_dir / "a_%03d.ts"),
        str(hls_dir / "audio.m3u8"),
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = stderr.decode(errors="replace")[-500:]
            log.error("FFmpeg audio transcode failed for %s: %s", filename, err)
            _jobs[filename] = {"status": "error", "error": err}
            return None
    except asyncio.CancelledError:
        _jobs.pop(filename, None)
        shutil.rmtree(hls_dir, ignore_errors=True)
        return None
    except FileNotFoundError:
        _jobs[filename] = {
            "status": "error",
            "error": "FFmpeg not found. Install FFmpeg to enable audio streaming.",
        }
        return None
    except Exception as e:
        _jobs[filename] = {"status": "error", "error": str(e)}
        return None

    return f"/media/{hls_dir.name}/audio.m3u8"


async def _extract_embedded_subtitles(
    source: Path,
    hls_dir: Path,
    subtitle_streams: list[dict],
    filename: str,
) -> list[dict[str, str]]:
    supported_codecs = {"subrip", "ass", "ssa", "mov_text", "webvtt"}
    tracks = []
    for stream in subtitle_streams:
        if stream["codec"] not in supported_codecs or stream["index"] < 0:
            continue
        output = hls_dir / f"subtitle_{stream['index']}.vtt"
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(source), "-map", f"0:{stream['index']}",
            "-c:s", "webvtt", "-f", "webvtt", str(output),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0 or not output.is_file():
                log.warning(
                    "Could not extract subtitle stream %s from %s: %s",
                    stream["index"], filename, stderr.decode(errors="replace")[-300:],
                )
                output.unlink(missing_ok=True)
                continue
        except Exception as e:
            log.warning("Subtitle extraction failed for %s stream %s: %s", filename, stream["index"], e)
            output.unlink(missing_ok=True)
            continue

        tracks.append({
            "id": output.name,
            "label": stream["title"] or stream["language"] or f"Subtitle {len(tracks) + 1}",
            "language": stream["language"] or "und",
            "src": f"/media/{hls_dir.name}/{output.name}",
            "kind": "embedded",
        })
        if len(tracks) >= 8:
            break
    return tracks


async def _transcode(
    filename: str,
    room_code: str,
    notify: Optional[Callable[[str, str, str, list[dict[str, str]]], Awaitable[None]]],
):
    transcode_started = time.monotonic()
    source = MEDIA_DIR / filename
    if not source.is_file():
        _jobs[filename] = {"status": "error", "error": "Source file missing"}
        return

    stem = source.stem
    hls_dir = MEDIA_DIR / f"{stem}_hls"

    _jobs[filename] = {"status": "probing", "hls_url": ""}
    log.info("transcode started file=%s room=%s", filename, room_code)

    # ---- optimise the raw source for progressive playback ----
    await _ensure_faststart(source, filename)

    # ---- probe ----
    info = await _probe(source)
    if not info:
        _jobs[filename] = {
            "status": "error",
            "error": "Could not read media info. Is FFmpeg installed?",
        }
        return

    # ---- audio-only upload (mp3/flac/wav/...) ----
    if info["height"] == 0:
        if not info["has_audio"]:
            _jobs[filename] = {
                "status": "error",
                "error": "No audio or video stream found in this file.",
            }
            return
        hls_url = await _transcode_audio(source, hls_dir, filename)
        if hls_url is None:
            return
        _jobs[filename] = {"status": "complete", "hls_url": hls_url}
        _tasks.pop(filename, None)
        log.info(
            "Audio HLS ready for %s -> %s elapsed_seconds=%.3f",
            filename, hls_url, time.monotonic() - transcode_started,
        )
        if notify:
            try:
                await notify(hls_url, room_code, filename, [])
            except Exception as e:
                log.error("Notify callback error: %s", e)
        return

    src_h = info["height"]
    src_w = info["width"]
    has_audio = info["has_audio"]

    # Pick quality levels that don't exceed source resolution
    qualities = [q for q in QUALITY_PRESETS if q["height"] <= src_h]
    if not qualities:
        qualities = [QUALITY_PRESETS[0]]  # at least one

    # Prepare output dir
    if hls_dir.exists():
        shutil.rmtree(hls_dir)
    hls_dir.mkdir(parents=True, exist_ok=True)

    _jobs[filename] = {"status": "transcoding", "hls_url": ""}

    # ---- colour management ----
    # Sources can be 10-bit and/or HDR (HLG/PQ BT.2020). Decoded as-is they would
    # keep their transfer curve, so the browser would show a washed-out or
    # over-bright picture. Tone-map HDR down to 8-bit SDR BT.709 when FFmpeg has
    # zscale/tonemap available; otherwise fall back to a straight 8-bit conversion.
    tonemap = _needs_tonemap(info)
    can_tonemap = tonemap and await _has_filter("zscale") and await _has_filter("tonemap")
    if tonemap and not can_tonemap:
        log.warning(
            "HDR/10-bit source %s but zscale/tonemap filters are unavailable; "
            "falling back to plain 8-bit conversion",
            filename,
        )
    elif tonemap:
        log.info("Tone-mapping HDR/10-bit source %s to SDR BT.709", filename)

    # ---- build ffmpeg command ----
    # Short segments cut on forced keyframes so players can start quickly and
    # buffer ahead in small chunks. GOP is derived from the source frame rate so
    # keyframes line up exactly with the segment grid.
    fps = float(info.get("fps") or 0.0)
    gop = max(2, round(fps * HLS_SEGMENT_SECONDS)) if fps > 0 else 48
    cmd: list[str] = [
        "ffmpeg", "-hide_banner", "-y",
        "-i", str(source),
        "-preset", "fast",
        "-sc_threshold", "0",
        "-g", str(gop), "-keyint_min", str(gop),
        "-force_key_frames", f"expr:gte(t,n_forced*{HLS_SEGMENT_SECONDS})",
    ]

    for i, q in enumerate(qualities):
        cmd += ["-map", "0:v:0"]
        if has_audio:
            cmd += ["-map", "0:a:0"]
        bps = _bitrate_bps(q["vbitrate"])
        cmd += [
            f"-filter:v:{i}", _video_filter(q["height"], tonemap, can_tonemap),
            f"-c:v:{i}", "libx264",
            f"-pix_fmt:v:{i}", "yuv420p",
            f"-b:v:{i}", q["vbitrate"],
        ]
        if bps:
            # Capped VBR with a 2-second buffer keeps rate control steady across segments.
            cmd += [f"-maxrate:v:{i}", str(bps), f"-bufsize:v:{i}", str(bps * 2)]
        if has_audio:
            cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", q["abitrate"]]

    # var_stream_map with readable names
    if has_audio:
        vsm = " ".join(
            f"v:{i},a:{i},name:{q['name']}" for i, q in enumerate(qualities)
        )
    else:
        vsm = " ".join(
            f"v:{i},name:{q['name']}" for i, q in enumerate(qualities)
        )

    cmd += [
        # Tag the whole ladder as limited-range 8-bit SDR BT.709 so players do not
        # guess (incorrectly) at the colour space and shift gamma or saturation.
        "-color_range", "tv",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-f", "hls",
        "-hls_time", str(HLS_SEGMENT_SECONDS),
        "-hls_playlist_type", "vod",
        "-hls_flags", "independent_segments",
        "-master_pl_name", "master.m3u8",
        "-var_stream_map", vsm,
        "-hls_segment_filename", str(hls_dir / "%v_%03d.ts"),
        str(hls_dir / "%v.m3u8"),
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()

        if proc.returncode != 0:
            err = stderr.decode(errors="replace")[-500:]
            log.error("FFmpeg failed for %s: %s", filename, err)
            _jobs[filename] = {"status": "error", "error": err}
            return
    except asyncio.CancelledError:
        _jobs.pop(filename, None)
        if hls_dir.exists():
            shutil.rmtree(hls_dir, ignore_errors=True)
        return
    except FileNotFoundError:
        _jobs[filename] = {
            "status": "error",
            "error": "FFmpeg not found. Install FFmpeg to enable adaptive streaming.",
        }
        return
    except Exception as e:
        _jobs[filename] = {"status": "error", "error": str(e)}
        return

    # ---- rewrite master playlist with RESOLUTION tags ----
    master = hls_dir / "master.m3u8"
    if master.is_file():
        lines = ["#EXTM3U"]
        for q in qualities:
            variant = hls_dir / f"{q['name']}.m3u8"
            if variant.is_file():
                # Compute target width preserving aspect ratio (even number)
                w = round(src_w * q["height"] / src_h)
                w += w % 2
                lines.append(
                    f"#EXT-X-STREAM-INF:BANDWIDTH={q['bandwidth']},"
                    f"RESOLUTION={w}x{q['height']}"
                )
                lines.append(f"{q['name']}.m3u8")
        master.write_text("\n".join(lines) + "\n")

    hls_url = f"/media/{stem}_hls/master.m3u8"
    embedded_tracks = await _extract_embedded_subtitles(
        source, hls_dir, info["subtitle_streams"], filename,
    )
    _jobs[filename] = {"status": "complete", "hls_url": hls_url}
    log.info(
        "HLS ready for %s -> %s elapsed_seconds=%.3f embedded_subtitles=%s",
        filename, hls_url, time.monotonic() - transcode_started, len(embedded_tracks),
    )

    # Clean up task reference
    _tasks.pop(filename, None)

    if notify:
        try:
            await notify(hls_url, room_code, filename, embedded_tracks)
        except Exception as e:
            log.error("Notify callback error: %s", e)
