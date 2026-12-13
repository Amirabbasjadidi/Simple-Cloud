"""Thumbnails for images, PDF, video and music, stored next to the file as <stored_name>.thumb.

- Images and PDF: the browser that first lists the file draws a scaled copy / page 1 and uploads a
  small JPEG (PUT). Small images (files.SMALL_IMAGE) get none: they are their own thumbnail.
- Video (MKV, AVI, HEVC... that browsers can't play too): ffmpeg grabs a mid-film frame here on first
  request, skipping black or blank ones.
- Music: the cover embedded in the file (ID3v2 APIC, as in most MP3s) is read here on first request.
An empty .thumb file means "tried, nothing to show", so nobody tries again.
"""
import os
import re
import shutil
import subprocess
import threading

from flask import Blueprint, abort, jsonify, request, send_file
from flask_login import login_required

from . import storage
from .files import _owned_file_or_404, is_video, preview_kind, thumb_path

bp = Blueprint("thumbs", __name__)

MAX_THUMB = 300 * 1024          # uploaded JPEG
MAX_COVER = 5 * 1024 * 1024     # embedded cover art
MAX_ID3 = 16 * 1024 * 1024      # tag bytes read while looking for the cover
IMAGE_MAGIC = [(b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"),
               (b"GIF8", "image/gif"), (b"RIFF", "image/webp")]


def image_type(data):
    for magic, mime in IMAGE_MAGIC:
        if data.startswith(magic) and (mime != "image/webp" or data[8:12] == b"WEBP"):
            return mime
    return None


def _syncsafe(b):
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def id3_cover(path):
    """Embedded cover image bytes of an ID3v2.3/2.4 tag, or None."""
    with open(path, "rb") as f:
        head = f.read(10)
        if len(head) < 10 or head[:3] != b"ID3" or head[3] not in (3, 4):
            return None
        if head[5] & 0x80:  # whole-tag unsynchronisation: rare, not worth decoding
            return None
        tag = f.read(min(_syncsafe(head[6:10]), MAX_ID3))
    pos = 0
    if head[5] & 0x40:  # extended header
        size = _syncsafe(tag[0:4]) if head[3] == 4 else int.from_bytes(tag[0:4], "big") + 4
        pos = size
    while pos + 10 <= len(tag):
        frame_id = tag[pos:pos + 4]
        if frame_id == b"\0\0\0\0":
            break
        size = _syncsafe(tag[pos + 4:pos + 8]) if head[3] == 4 else int.from_bytes(tag[pos + 4:pos + 8], "big")
        body = tag[pos + 10:pos + 10 + size]
        pos += 10 + size
        if frame_id != b"APIC" or len(body) < 4 or size > MAX_COVER:
            continue
        enc = body[0]
        mime_end = body.find(b"\0", 1)
        if mime_end < 0:
            continue
        i = mime_end + 2  # skip the mime terminator and the picture type byte
        term = b"\0\0" if enc in (1, 2) else b"\0"
        while i < len(body):  # description, terminated in its encoding (UTF-16 ends on an even offset)
            j = body.find(term, i)
            if j < 0:
                break
            if len(term) == 2 and (j - (mime_end + 2)) % 2:
                i = j + 1
                continue
            data = body[j + len(term):]
            return data if image_type(data) else None
        return None
    return None


# ffmpeg reads only this one file, as a plain video container: playlist/concat formats (HLS, ffconcat...)
# could make it pull in other files or URLs, so a crafted upload can't leak them into its thumbnail.
FFMPEG_INPUT = ["-hide_banner", "-protocol_whitelist", "file",
                "-format_whitelist", "matroska,mov,avi,flv,asf,mpeg,mpegts,ogg"]
_ffmpeg_slots = threading.BoundedSemaphore(2)  # per worker: a folder of films doesn't swamp the CPU
FRAME_AT = (0.5, 0.35, 0.65, 0.2)  # share of the duration: mid-film first, then elsewhere if it's dark
DARK_MEAN, FLAT_STDEV = 40, 12     # luma 16..235: a black or one-colour frame (night scene, title card)
_STATS = re.compile(rb"mean:\[(\d+).*?stdev:\[([\d.]+)")


def _frame(ffmpeg, path, at):
    """(JPEG 320 px wide, (luma mean, luma stdev) or None) of the frame at `at` seconds."""
    r = subprocess.run([ffmpeg, "-nostdin", *FFMPEG_INPUT, "-v", "info", "-ss", f"{at:.2f}", "-i", path, "-frames:v", "1",
                        "-vf", "scale=320:-2,showinfo", "-q:v", "5", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                       capture_output=True, timeout=60)
    m = _STATS.search(r.stderr)
    return r.stdout, (int(m[1]), float(m[2])) if m else None


def video_frame(path):
    """A JPEG frame from the middle of the video that isn't black or blank, or None."""
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        return None
    best, best_spread = None, -1.0
    with _ffmpeg_slots:
        try:
            out = subprocess.run([ffprobe, *FFMPEG_INPUT, "-v", "error", "-show_entries", "format=duration",
                                  "-of", "csv=p=0", path], capture_output=True, timeout=30).stdout
            duration = float(out.strip() or 0)  # 0 (unknown): only the first frame is tried
            for at in dict.fromkeys([duration * share for share in FRAME_AT] + [0]):
                jpeg, stats = _frame(ffmpeg, path, at)
                if image_type(jpeg) != "image/jpeg" or len(jpeg) > MAX_THUMB:
                    continue
                if stats is None or (stats[0] >= DARK_MEAN and stats[1] >= FLAT_STDEV):
                    return jpeg
                if stats[1] > best_spread:  # all dark: keep the one with the most to see
                    best, best_spread = jpeg, stats[1]
        except (subprocess.TimeoutExpired, ValueError):
            pass
    return best


@bp.route("/files/<int:file_id>/thumb", methods=["GET"])
@login_required
def thumb(file_id):
    row = _owned_file_or_404(file_id)
    path = thumb_path(row["stored_name"])
    if not os.path.exists(path) and (is_video(row) or preview_kind(row["mime_type"]) == "audio"):
        try:
            source = storage.abs_path(row["stored_name"])
            made = video_frame(source) if is_video(row) else id3_cover(source)
        except OSError:
            made = None
        tmp = f"{path}.{threading.get_ident()}.tmp"  # two requests at once: each writes its own, the last wins
        with open(tmp, "wb") as f:
            f.write(made or b"")
        os.replace(tmp, path)
    try:
        with open(path, "rb") as f:
            mime = image_type(f.read(12))
    except OSError:
        abort(404)
    if not mime:
        abort(404)
    resp = send_file(path, mimetype=mime, conditional=True, max_age=86400)
    resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


@bp.route("/files/<int:file_id>/thumb", methods=["PUT"])
@login_required
def put_thumb(file_id):
    """A JPEG drawn by the browser (a scaled image, PDF page 1, a video frame); an empty body = no thumbnail."""
    row = _owned_file_or_404(file_id)
    if preview_kind(row["mime_type"]) not in ("image", "pdf", "video") and not is_video(row):
        return jsonify(success=False, error="This file type has no generated thumbnail."), 400
    if (request.content_length or 0) > MAX_THUMB:
        return jsonify(success=False, error="Thumbnail too large."), 413
    data = request.get_data(cache=False)
    if data and image_type(data) != "image/jpeg":
        return jsonify(success=False, error="Thumbnail must be a JPEG image."), 400
    path = thumb_path(row["stored_name"])
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return jsonify(success=True, thumb="ready" if data else "none")
