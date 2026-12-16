"""Share links of file hosts become direct downloads (no network: the hosts' answers are stubbed)."""
import base64
import io
import json
import logging
import os
import struct
import zipfile
from urllib.parse import parse_qs, urlsplit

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


def test_picofile_link(monkeypatch):
    real = "https://s101.picofile.com/d/tzv0icgMAbTiOJ/1130.mp4"
    calls = []

    def answer(body):
        def fake(url, cfg, method="GET", **kw):
            calls.append((url, method))
            return body, url
        return fake
    monkeypatch.setattr(hosts, "fetch_bytes", answer(json.dumps({"url": real}).encode()))
    src = hosts.resolve("https://www.picofile.com/f/6RA75cWrF3/1130.mp4", {})
    assert src.url == real and src.html_error
    assert calls == [("https://www.picofile.com/api/f/6RA75cWrF3/generate-link", "POST")]
    monkeypatch.setattr(hosts, "fetch_bytes", answer(b'{"url": "https://evil.test/x"}'))
    with pytest.raises(FetchError, match="unexpected"):
        hosts.resolve("https://picofile.com/f/6RA75cWrF3", {})

    def gone(url, cfg, **kw):
        raise FetchError("HTTP 404")
    monkeypatch.setattr(hosts, "fetch_bytes", gone)
    with pytest.raises(FetchError, match="not found"):
        hosts.resolve("https://www.picofile.com/f/NOPE/x.zip", {})
    with pytest.raises(FetchError, match="no file id"):
        hosts.resolve("https://www.picofile.com/about", {})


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
    with pytest.raises(FetchError, match="not found"):  # a folder link asks the API too
        hosts.resolve("https://mega.nz/folder/AbCd1234#" + b64url(os.urandom(16)), {})
    with pytest.raises(FetchError, match="whole folder"):
        hosts.resolve("https://mega.nz/folder/AbCd1234#" + b64url(os.urandom(16)) + "/file/XyZ", {})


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


def test_mediafire_folder_walks_subfolders(monkeypatch):
    answers = {
        ("get_info", "root"): {"folder_info": {"name": "Farms"}},
        ("files", "root"): {"files": [{"filename": "a.txt", "size": "5", "links": {"normal_download": "https://www.mediafire.com/file/1/a.txt/file"}}]},
        ("folders", "root"): {"folders": [{"folderkey": "sub", "name": "Sub"}]},
        ("files", "sub"): {"files": [{"filename": "b.txt", "size": "7", "links": {"normal_download": "https://www.mediafire.com/file/2/b.txt/file"}}]},
        ("folders", "sub"): {},
    }

    def api(url, cfg):
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        key = ("get_info" if "get_info" in url else q["content_type"], q["folder_key"])
        body = answers[key] if key[0] == "get_info" else {"folder_content": dict(answers[key], more_chunks="no")}
        return json.dumps({"response": dict(body, result="Success")}).encode(), url
    monkeypatch.setattr(hosts, "fetch_bytes", api)
    src = hosts.resolve("https://www.mediafire.com/folder/root/Farms", {})
    assert src.name == "Farms.zip" and [(p, s) for p, s, _ in src.files] == [("a.txt", 5), ("Sub/b.txt", 7)]


def test_mega_folder(monkeypatch):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    master = os.urandom(16)

    def node(h, parent, t, name, raw):
        aes = struct.pack(">4I", *(a ^ b for a, b in zip(struct.unpack(">8I", raw)[:4], struct.unpack(">8I", raw)[4:]))) if t == 0 else raw
        attrs = b"MEGA" + json.dumps({"n": name}).encode()
        attrs += b"\0" * (-len(attrs) % 16)
        enc = Cipher(algorithms.AES(aes), modes.CBC(bytes(16))).encryptor()
        ecb = Cipher(algorithms.AES(master), modes.ECB()).encryptor()
        return {"h": h, "p": parent, "t": t, "s": 3, "a": b64url(enc.update(attrs) + enc.finalize()),
                "k": f"ROOT:{b64url(ecb.update(raw) + ecb.finalize())}"}
    nodes = [node("ROOT", "owner", 1, "Films", os.urandom(16)), node("SUB", "ROOT", 1, "Sub", os.urandom(16)),
             node("F1", "ROOT", 0, "a.mkv", os.urandom(32)), node("F2", "SUB", 0, "b.mkv", os.urandom(32))]
    asked = []

    def api(url, cfg, method="GET", body=None):
        cmd = json.loads(body)[0]
        asked.append((url, cmd))
        return json.dumps([{"f": nodes}] if cmd["a"] == "f" else [{"g": f"https://gfs.example/{cmd['n']}", "s": 3}]).encode(), url
    monkeypatch.setattr(hosts, "fetch_bytes", api)
    src = hosts.resolve(f"https://mega.nz/folder/ROOT#{b64url(master)}", {})
    assert src.name == "Films.zip" and [p for p, _, _ in src.files] == ["Sub/b.mkv", "a.mkv"]
    assert src.files[1][2]().url == "https://gfs.example/F1" and asked[-1][0].endswith("&n=ROOT")
    sub = hosts.resolve(f"https://mega.nz/folder/ROOT#{b64url(master)}/folder/SUB", {})
    assert sub.name == "Sub.zip" and [p for p, _, _ in sub.files] == ["b.mkv"]


def test_folder_job_saves_one_zip(two_users, srv, monkeypatch):
    alice, _ = two_users
    base = f"http://public.test:{srv.server_address[1]}"
    files = [("Sub/a.txt", 5, lambda: hosts.Source(f"{base}/a")), ("../../evil.txt", 5, lambda: hosts.Source(f"{base}/b")),
             ("Sub/a.txt", 5, lambda: hosts.Source(f"{base}/c", decrypt=bytes.upper))]
    monkeypatch.setattr(jobs.hosts, "resolve", lambda url, cfg: hosts.Source(None, "Farms.zip", files=files))
    job = wait(alice, alice.post("/api/fetch", json={"url": "https://www.mediafire.com/folder/x"}).json["jobs"][0]["id"])
    assert job["status"] == "done" and job["name"] == "Farms.zip" and job["done_bytes"] > 15
    z = zipfile.ZipFile(io.BytesIO(alice.get(f"/files/{job['file_id']}/download").data))
    assert {i.filename: z.read(i) for i in z.infolist()} == {"Sub/a.txt": b"hello", "evil.txt": b"hello", "Sub/a (2).txt": b"HELLO"}
    # a file of the folder that fails fails the whole job, and nothing is kept
    files.append(("x", 1, lambda: hosts.Source(f"{base}/redir/http__10.0.0.1/")))
    job = wait(alice, alice.post("/api/fetch", json={"url": "https://www.mediafire.com/folder/x"}).json["jobs"][0]["id"])
    assert job["status"] == "failed" and "not allowed" in job["error"]
    assert len(alice.get("/api/files").json["files"]) == 1
