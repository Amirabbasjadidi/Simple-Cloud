"""Video thumbnails (MKV and others browsers can't play) are made by ffmpeg on the first GET."""
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from conftest import upload
from simplecloud import thumbs

needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="no ffmpeg")


def make_video(path, seconds=3):
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=640x360:rate=10",
                    "-c:v", "mpeg4", str(path)], check=True)
    return path.read_bytes()


def listed(client, name):
    return next(f for f in client.get("/api/files").json["files"] if f["name"] == name)


@needs_ffmpeg
def test_mkv_gets_a_frame(two_users, tmp_path):
    alice, bob = two_users
    upload(alice, "film.mkv", make_video(tmp_path / "v.mkv"))
    f = listed(alice, "film.mkv")
    assert f["preview_kind"] is None and f["thumb"] == "missing"  # browsers can't play it; the server can
    assert bob.get(f["thumb_url"]).status_code == 404
    r = alice.get(f["thumb_url"])
    assert r.status_code == 200 and r.headers["Content-Type"] == "image/jpeg" and r.data[:3] == b"\xff\xd8\xff"
    assert listed(alice, "film.mkv")["thumb"] == "ready"


def luma(jpeg, tmp_path):
    """(mean, stdev) of a JPEG's brightness, measured by ffmpeg."""
    (tmp_path / "t.jpg").write_bytes(jpeg)
    err = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(tmp_path / "t.jpg"), "-vf", "showinfo", "-f", "null", "-"],
                         capture_output=True).stderr
    m = thumbs._STATS.search(err)
    return int(m[1]), float(m[2])


@needs_ffmpeg
def test_frame_comes_from_mid_film_and_skips_black(tmp_path):
    """Black for the first 6 s of 10 (like titles or a dark opening): the middle (5 s) is black too,
    so another point is tried; an all-black video still gets its least-blank frame."""
    film = tmp_path / "dark-start.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:size=640x360:duration=6:rate=10",
                    "-f", "lavfi", "-i", "testsrc=size=640x360:duration=4:rate=10",
                    "-filter_complex", "[0][1]concat=n=2:v=1", "-c:v", "mpeg4", str(film)], check=True)
    mean, stdev = luma(thumbs.video_frame(str(film)), tmp_path)
    assert mean >= thumbs.DARK_MEAN and stdev >= thumbs.FLAT_STDEV
    black = tmp_path / "black.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:size=640x360:duration=4:rate=10",
                    "-c:v", "mpeg4", str(black)], check=True)
    assert thumbs.video_frame(str(black))[:3] == b"\xff\xd8\xff"


@needs_ffmpeg
def test_playlist_disguised_as_video_reads_nothing_else(app, two_users, tmp_path):
    """An ffconcat playlist named .mkv that points at a file next to it (absolute paths are refused
    by ffmpeg anyway): without the format whitelist its thumbnail would show that other file."""
    alice, _ = two_users
    fid = upload(alice, "evil.mkv", b"ffconcat version 1.0\nfile 'secret.mkv'\n").json["id"]
    conn = sqlite3.connect(app.config["DATABASE"])
    stored = conn.execute("SELECT stored_name FROM files WHERE id = ?", (fid,)).fetchone()[0]
    conn.close()
    make_video(Path(app.config["UPLOAD_FOLDER"], stored).parent / "secret.mkv")
    f = listed(alice, "evil.mkv")
    assert alice.get(f["thumb_url"]).status_code == 404
    assert listed(alice, "evil.mkv")["thumb"] == "none"


def test_without_ffmpeg_videos_have_no_thumbnail(two_users, monkeypatch):
    alice, _ = two_users
    monkeypatch.setattr(thumbs.shutil, "which", lambda name: None)
    upload(alice, "film.avi", b"RIFF....AVI ")
    f = listed(alice, "film.avi")
    assert alice.get(f["thumb_url"]).status_code == 404
    assert listed(alice, "film.avi")["thumb"] == "none"
    assert listed(alice, "film.avi")["streamable"] is True
