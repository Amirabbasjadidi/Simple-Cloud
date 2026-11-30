import glob
import hashlib
import io
import os
import struct
import zipfile

import pytest

from conftest import login, upload
from simplecloud.apps import ApkError, manifest_versions, read_apk, version_code
from test_admin import setup
from test_devices import bearer, pair

REAL_APKS = glob.glob(r"D:\Claude\Simple-Cloud-Android\app\build\outputs\apk\*\*.apk")


def axml(version_code, version_name, utf8=False, resource_map=True):
    """A minimal binary AndroidManifest.xml: <manifest android:versionCode=.. android:versionName=..>."""
    strings = ["versionCode", "versionName", "android", "http://schemas.android.com/apk/res/android",
               "manifest", version_name]
    blobs = []
    for s in strings:
        if utf8:
            b = s.encode()
            blobs.append(bytes([len(s), len(b)]) + b + b"\0")
        else:
            blobs.append(struct.pack("<H", len(s)) + s.encode("utf-16-le") + b"\0\0")
    offsets, pos = [], 0
    for b in blobs:
        offsets.append(pos)
        pos += len(b)
    data = b"".join(blobs)
    data += b"\0" * (-len(data) % 4)
    header = 28 + 4 * len(strings)
    pool = struct.pack("<HHIIIIII", 0x0001, 28, header + len(data), len(strings), 0, 0x100 if utf8 else 0, header, 0)
    pool += struct.pack(f"<{len(strings)}I", *offsets) + data
    res = struct.pack("<HHI", 0x0180, 8, 16) + struct.pack("<II", 0x0101021b, 0x0101021c) if resource_map else b""
    attrs = struct.pack("<IIIHBBI", 3, 0, 0xFFFFFFFF, 8, 0, 0x10, version_code)
    attrs += struct.pack("<IIIHBBI", 3, 1, 5, 8, 0, 0x03, 5)
    elem = struct.pack("<HHIII", 0x0102, 16, 16 + 20 + len(attrs), 1, 0xFFFFFFFF)
    elem += struct.pack("<IIHHHHHH", 0xFFFFFFFF, 4, 20, 20, 2, 0, 0, 0) + attrs
    body = pool + res + elem
    return struct.pack("<HHI", 0x0003, 8, 8 + len(body)) + body


def apk(version_code, version_name):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("AndroidManifest.xml", axml(version_code, version_name))
        z.writestr("classes.dex", b"dex\n035\0")
    return buf.getvalue()


@pytest.mark.parametrize("utf8", [False, True])
@pytest.mark.parametrize("resource_map", [True, False])
def test_manifest_parser(utf8, resource_map):
    assert manifest_versions(axml(10203, "1.2.3", utf8, resource_map)) == (10203, "1.2.3")
    with pytest.raises(ApkError):
        manifest_versions(b"<manifest/>")


def test_version_code():
    assert [version_code(v) for v in ("1.0.1", "v2.3.4", " 1.10.0 ", "10203", 10203)] == [10001, 20304, 11000, 10203, 10203]
    assert [version_code(v) for v in ("1.0", "1.100.0", "x", "0", "-5", "1.0.1.2")] == [None] * 6


@pytest.mark.skipif(not REAL_APKS, reason="no APK built in the Android repo")
def test_real_apk():
    info = read_apk(REAL_APKS[0])
    assert info["version_code"] >= 1 and info["version_name"] and len(info["sha256"]) == 64


def post_apk(client, data, force=False):
    form = {"apk": (io.BytesIO(data), "simplecloud.apk")}
    if force:
        form["force"] = "1"
    return client.post("/api/admin/app/android", data=form, content_type="multipart/form-data")


def test_upload_update_and_public_endpoints(app):
    boss, alice, _ = setup(app)
    anon = app.test_client()
    anon.set_cookie("lang", "en")
    assert anon.get("/api/app/android").status_code == 404
    assert anon.get("/app/android.apk").status_code == 404
    assert b"not available" in anon.get("/app").data

    assert post_apk(alice, apk(1, "0.1.0")).status_code == 403  # admins only
    assert post_apk(boss, b"not a zip").status_code == 400
    data = apk(10203, "1.2.3")
    r = post_apk(boss, data)
    assert r.json["success"] and r.json["app"]["version_code"] == 10203
    assert os.path.isfile(os.path.join(os.path.dirname(app.config["DATABASE"]), "app", "android.apk"))

    r = boss.patch("/api/admin/app/android", json={"notes": {"fa": "تغییرات", "en": "Changes"}, "min_version_code": 10000})
    assert r.json["success"]
    assert boss.patch("/api/admin/app/android", json={"min_version_code": "x"}).status_code == 400
    assert boss.patch("/api/admin/app/android", json={"min_version_code": "1.0.1"}).json["app"]["min_version_code"] == 10001
    assert boss.patch("/api/admin/app/android", json={"min_version_code": ""}).json["app"]["min_version_code"] is None
    assert boss.patch("/api/admin/app/android", json={"min_version_code": 10000}).json["success"]

    info = anon.get("/api/app/android").json
    assert info == {"version_name": "1.2.3", "version_code": 10203, "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(), "download_url": "/app/android.apk",
                    "notes": {"fa": "تغییرات", "en": "Changes"}, "min_version_code": 10000,
                    "uploaded_at": info["uploaded_at"]}
    r = anon.get("/app/android.apk")
    assert r.data == data and r.mimetype == "application/vnd.android.package-archive"
    assert "simplecloud-1.2.3.apk" in r.headers["Content-Disposition"]
    r = anon.get("/app/android.apk", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and r.data == data[:10]
    page = anon.get("/app").data.decode()
    assert "1.2.3" in page and "Changes" in page and 'data-qr="http://localhost/app/android.apk"' in page
    assert "تغییرات" in app.test_client().get("/app").data.decode()  # Persian (the default) notes

    # a lower versionCode needs force; notes and the minimum carry over to the new APK
    r = post_apk(boss, apk(10100, "1.1.0"))
    assert r.status_code == 409 and r.json["downgrade"] and r.json["current"] == "1.2.3"
    assert anon.get("/api/app/android").json["version_code"] == 10203
    assert post_apk(boss, apk(10100, "1.1.0"), force=True).json["app"]["notes"]["en"] == "Changes"
    assert not [f for f in os.listdir(os.path.join(os.path.dirname(app.config["DATABASE"]), "app")) if f.endswith(".tmp")]
    events = [e["event"] for e in boss.get("/api/admin/events").json["events"]]
    assert events.count("admin_app_upload") == 2 and "admin_app_update" in events


def test_paired_app_can_check_for_updates(two_users, app):
    alice, _ = two_users
    token, _ = pair(app, alice)
    phone = app.test_client()
    assert phone.get("/api/app/android", headers=bearer(token)).status_code == 404  # not 403
    assert phone.get("/app", headers=bearer(token)).status_code == 200


def test_trash_list_has_days(two_users, app):
    alice, _ = two_users
    assert alice.get("/api/trash").json["days"] == app.config["TRASH_DAYS"]


def test_image_thumbnails(two_users):
    alice, _ = two_users
    small = upload(alice, "small.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 100).json["id"]
    big = upload(alice, "big.jpg", b"\xff\xd8\xff\xe0" + b"\0" * 200_000).json["id"]
    files = {f["name"]: f for f in alice.get("/api/files").json["files"]}
    assert files["small.png"]["thumb"] == "none"  # its own thumbnail
    assert files["big.jpg"]["thumb"] == "missing"
    jpeg = b"\xff\xd8\xff\xe0" + b"\0" * 50
    assert alice.put(f"/files/{big}/thumb", data=jpeg).json["thumb"] == "ready"
    assert alice.get(f"/files/{big}/thumb").data == jpeg
    assert [f for f in alice.get("/api/files").json["files"] if f["id"] == big][0]["thumb"] == "ready"
    assert alice.put(f"/files/{small}/thumb", data=b"").json["thumb"] == "none"


class FakeResponse:
    def __init__(self, status=200, body=b"", data=None):
        self.status_code, self.content, self.data = status, body, data
        self.text = body.decode(errors="replace")

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(str(self.status_code))

    def json(self):
        return self.data

    def iter_content(self, n):
        return [self.content[i:i + n] for i in range(0, len(self.content), n)]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_github(monkeypatch, data, sha=None, assets=None):
    import requests
    import simplecloud.apps as apps_mod
    base = "https://github.com/Amirabbasjadidi/Simple-Cloud-Android/releases/download/v1.2.3/"
    if assets is None:
        assets = [{"name": "simplecloud-1.2.3.apk", "browser_download_url": base + "simplecloud-1.2.3.apk"},
                  {"name": "simplecloud-1.2.3.apk.sha256", "browser_download_url": base + "simplecloud-1.2.3.apk.sha256"}]
    sha = sha or hashlib.sha256(data).hexdigest()
    calls = []

    def get(url, **kw):
        calls.append(url)
        if url.endswith("/releases/latest"):
            return FakeResponse(data={"tag_name": "v1.2.3", "assets": assets})
        if url.endswith(".sha256"):
            return FakeResponse(body=f"{sha}  simplecloud-1.2.3.apk\n".encode())
        if url.endswith(".apk"):
            return FakeResponse(body=data)
        raise requests.ConnectionError(url)
    monkeypatch.setattr(apps_mod.requests, "get", get)
    return calls


def test_fetch_from_github(app, monkeypatch):
    boss, alice, _ = setup(app)
    data = apk(10203, "1.2.3")
    calls = fake_github(monkeypatch, data)
    assert alice.post("/api/admin/app/android/github", json={}).status_code == 403
    r = boss.post("/api/admin/app/android/github", json={})
    assert r.json["success"] and r.json["app"]["version_name"] == "1.2.3"
    assert calls[0] == "https://api.github.com/repos/Amirabbasjadidi/Simple-Cloud-Android/releases/latest"
    assert app.test_client().get("/app/android.apk").data == data
    assert boss.post("/api/admin/app/android/github", json={}).json["unchanged"]  # same file again
    events = boss.get("/api/admin/events").json["events"]
    assert [e["details"]["source"] for e in events if e["event"] == "admin_app_upload"] == ["github"]

    fake_github(monkeypatch, apk(10100, "1.1.0"))  # an older release needs force
    assert boss.post("/api/admin/app/android/github", json={}).status_code == 409
    assert boss.post("/api/admin/app/android/github", json={"force": True}).json["app"]["version_code"] == 10100


@pytest.mark.parametrize("case", ["bad_sha", "no_apk", "other_host", "no_sha_file", "offline"])
def test_fetch_from_github_failures(app, monkeypatch, case):
    boss, _, _ = setup(app)
    data = apk(10203, "1.2.3")
    if case == "bad_sha":
        fake_github(monkeypatch, data, sha="0" * 64)
    elif case == "no_apk":
        fake_github(monkeypatch, data, assets=[])
    elif case == "other_host":
        fake_github(monkeypatch, data, assets=[{"name": "simplecloud-1.2.3.apk", "browser_download_url": "https://evil.example/x.apk"}])
    elif case == "no_sha_file":
        fake_github(monkeypatch, data, assets=[{"name": "simplecloud-1.2.3.apk", "browser_download_url":
                    "https://github.com/Amirabbasjadidi/Simple-Cloud-Android/releases/download/v1.2.3/simplecloud-1.2.3.apk"}])
    else:
        import requests
        import simplecloud.apps as apps_mod

        def offline(url, **kw):
            raise requests.ConnectionError("no network")
        monkeypatch.setattr(apps_mod.requests, "get", offline)
    r = boss.post("/api/admin/app/android/github", json={})
    assert r.status_code == 400 and not r.json["success"]
    assert app.test_client().get("/api/app/android").status_code == 404
    assert not os.listdir(os.path.join(os.path.dirname(app.config["DATABASE"]), "app"))  # no temp files left
