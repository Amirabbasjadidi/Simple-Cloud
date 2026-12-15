"""Share links of file hosts become direct downloads (no network: the hosts' answers are stubbed)."""
import base64
import json
import logging
import os
import struct

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from simplecloud import hosts, jobs
from simplecloud.fetch import FetchError
from test_jobs import srv, wait  # noqa: F401  (fixture reused)
from test_ssrf import fake_dns  # noqa: F401


def b64url(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def test_plain_urls_stay_as_they_are():
    assert hosts.resolve("https://example.com/a.zip", {}) == hosts.Source("https://example.com/a.zip")


def test_dropbox_and_drive_links():
    src = hosts.resolve("https://www.dropbox.com/scl/fi/abc/film.mkv?rlkey=xyz&dl=0", {})
    assert src.url == "https://www.dropbox.com/scl/fi/abc/film.mkv?rlkey=xyz&dl=1" and src.html_error
    for link in ("https://drive.google.com/file/d/1AbCdEfGhIjKlMn/view?usp=sharing",
                 "https://drive.google.com/open?id=1AbCdEfGhIjKlMn", "https://drive.google.com/uc?id=1AbCdEfGhIjKlMn&export=download"):
        assert hosts.resolve(link, {}).url == \
            "https://drive.usercontent.google.com/download?id=1AbCdEfGhIjKlMn&export=download&confirm=t"
    with pytest.raises(FetchError, match="no file id"):
        hosts.resolve("https://drive.google.com/drive/folders/", {})


def test_mediafire_page(monkeypatch):
    real = "https://download2390.mediafire.com/abc/x/film.mkv"
    pages = [f'<a id="downloadButton" data-scrambled-url="{base64.b64encode(real.encode()).decode()}">'.encode(),
             f'<a aria-label="Download file" href="{real}" id="downloadButton">'.encode()]
    for page in pages:
        monkeypatch.setattr(hosts, "fetch_bytes", lambda url, cfg, p=page: (p, url))
        assert hosts.resolve("https://www.mediafire.com/file/abc/film.mkv/file", {}).url == real
    monkeypatch.setattr(hosts, "fetch_bytes", lambda url, cfg: (b'<a href="https://evil.test/x">', url))
    with pytest.raises(FetchError, match="no download link"):
        hosts.resolve("https://www.mediafire.com/file/abc/film.mkv/file", {})


def mega_file(plain, name):
    """A file as Mega stores it: (link key, encrypted attributes, encrypted bytes)."""
    raw = os.urandom(32)
    a = struct.unpack(">8I", raw)
    aes = struct.pack(">4I", *(a[i] ^ a[i + 4] for i in range(4)))
    attrs = b"MEGA" + json.dumps({"n": name}).encode()
    attrs += b"\0" * (-len(attrs) % 16)
    enc = Cipher(algorithms.AES(aes), modes.CBC(bytes(16))).encryptor()
    at = b64url(enc.update(attrs) + enc.finalize())
    ctr = Cipher(algorithms.AES(aes), modes.CTR(struct.pack(">4I", a[4], a[5], 0, 0))).encryptor()
    return b64url(raw), at, ctr.update(plain)


def test_mega_file_link(monkeypatch):
    plain = os.urandom(100_000)
    key, at, data = mega_file(plain, "فیلم.mkv")
    asked = []

    def api(url, cfg, method="GET", body=None):
        asked.append((url, method, json.loads(body)))
        return json.dumps([{"s": len(data), "at": at, "g": "https://gfs.example/dl/x"}]).encode(), url
    monkeypatch.setattr(hosts, "fetch_bytes", api)
    for link in (f"https://mega.nz/file/AbCd1234#{key}", f"https://mega.nz/#!AbCd1234!{key}"):
        src = hosts.resolve(link, {})
        assert src.url == "https://gfs.example/dl/x" and src.name == "فیلم.mkv"
        assert b"".join(src.decrypt(data[i:i + 7000]) for i in range(0, len(data), 7000)) == plain
    assert asked[0][1] == "POST" and asked[0][2][0]["p"] == "AbCd1234"
    # a wrong key is caught by the attributes, not by writing garbage
    with pytest.raises(FetchError, match="key in the link is wrong"):
        hosts.resolve(f"https://mega.nz/file/AbCd1234#{mega_file(b'', 'x')[0]}", {})


def test_mega_errors(monkeypatch):
    monkeypatch.setattr(hosts, "fetch_bytes", lambda url, cfg, method="GET", body=None: (b"[-9]", url))
    key = mega_file(b"", "x")[0]
    with pytest.raises(FetchError, match="not found"):
        hosts.resolve(f"https://mega.nz/file/AbCd1234#{key}", {})
    with pytest.raises(FetchError, match="no key"):
        hosts.resolve("https://mega.nz/file/AbCd1234", {})
    with pytest.raises(FetchError, match="folder"):
        hosts.resolve(f"https://mega.nz/folder/AbCd1234#{key}", {})


def test_job_uses_the_hosts_name_and_decryption(two_users, srv, monkeypatch, app, caplog):
    caplog.set_level(logging.INFO, logger=app.logger.name)
    alice, _ = two_users
    page = f"http://public.test:{srv.server_address[1]}/cd"
    monkeypatch.setattr(jobs.hosts, "resolve", lambda url, cfg: hosts.Source(page, "film.mkv", bytes.upper))
    job = wait(alice, alice.post("/api/fetch", json={"url": "https://mega.nz/file/x#secretkey"}).json["jobs"][0]["id"])
    assert job["status"] == "done" and job["name"] == "film.mkv"
    fid = job["file_id"]
    assert alice.get(f"/files/{fid}/download").data == b"HELLO"
    assert "fetch_ok" in caplog.text and "secretkey" not in caplog.text  # a Mega link's key isn't logged
    # a host that answers with a web page instead of the file (private file, sign-in page) fails cleanly
    real = jobs.fetch_to_file
    monkeypatch.setattr(jobs, "fetch_to_file", lambda *a, **k: (real(*a, **k)[0], 5, "text/html; charset=utf-8"))
    monkeypatch.setattr(jobs.hosts, "resolve", lambda url, cfg: hosts.Source(page, html_error=hosts.NOT_PUBLIC))
    job = wait(alice, alice.post("/api/fetch", json={"url": page}).json["jobs"][0]["id"])
    assert job["status"] == "failed" and job["error"] == hosts.NOT_PUBLIC
    assert len(alice.get("/api/files").json["files"]) == 1
