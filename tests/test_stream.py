import time

from conftest import add_user, login, upload
from test_devices import bearer, pair

MOVIE = bytes(range(256)) * 40  # 10 KB


def link(client, file_id, **kw):
    return client.post(f"/api/files/{file_id}/stream", **kw)


def path_of(url):
    return url.split("://", 1)[1].split("/", 1)[1].join(["/", ""])


def test_stream_link_plays_without_signing_in_and_seeks(app, two_users):
    alice, bob = two_users
    fid = upload(alice, "فیلم.mkv", MOVIE).json["id"]
    files = alice.get("/api/files").json["files"]
    assert files[0]["streamable"] is True
    r = link(alice, fid).json
    assert r["url"].startswith("http://") and r["url"].endswith(".mkv") and r["expires_at"] > time.time() + 11 * 3600
    player = app.test_client()  # VLC: no cookie, no token
    url = path_of(r["url"])
    assert player.get(url).data == MOVIE
    part = player.get(url, headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.data == MOVIE[100:200]
    assert player.head(url).status_code == 200
    # someone else's file: no link; a tampered link: nothing
    assert link(bob, fid).status_code == 404
    token = url.split("/")[2]
    forged = token[:-3] + ("A" if token[-3] != "A" else "B") + token[-2:]
    assert player.get(url.replace(token, forged)).status_code == 404


def test_stream_link_dies_with_the_file_or_password(app, two_users):
    alice, _ = two_users
    fid = upload(alice, "a.mp4", MOVIE).json["id"]
    url = path_of(link(alice, fid).json["url"])
    player = app.test_client()
    assert player.get(url).status_code == 200
    assert alice.post("/api/account/password", json={"current_password": "pw-" + "x" * 8,
                                                     "new_password": "new-" + "y" * 10}).json["success"]
    assert player.get(url).status_code == 404  # every link of this user stops
    url2 = path_of(link(alice, fid).json["url"])
    assert player.get(url2).status_code == 200
    alice.delete(f"/api/files/{fid}")
    assert player.get(url2).status_code == 404


def test_only_media_and_apps_can_ask(app, two_users):
    alice, _ = two_users
    doc = upload(alice, "notes.txt").json["id"]
    assert link(alice, doc).status_code == 400
    assert alice.get("/api/files").json["files"][0]["streamable"] is False
    song = upload(alice, "song.flac", MOVIE).json["id"]
    token, _ = pair(app, alice)
    r = app.test_client().post(f"/api/files/{song}/stream", headers=bearer(token))  # the Android app
    assert r.status_code == 200 and app.test_client().get(path_of(r.json["url"])).data == MOVIE


def test_admin_sets_how_long_links_last(app, two_users, monkeypatch):
    alice, _ = two_users
    add_user(app, "boss", is_admin=1)
    boss = app.test_client()
    login(app, boss, "boss")
    assert boss.get("/api/admin/settings").json["stream_hours"] == 12  # default
    for bad in (0, -1, 721, "x", None):
        assert boss.patch("/api/admin/settings", json={"stream_hours": bad}).status_code == 400
    assert alice.patch("/api/admin/settings", json={"stream_hours": 5}).status_code == 403
    assert boss.patch("/api/admin/settings", json={"stream_hours": 3}).json["success"]
    fid = upload(alice, "a.mp4", MOVIE).json["id"]
    r = link(alice, fid).json
    assert r["valid_hours"] == 3 and abs(r["expires_at"] - time.time() - 3 * 3600) < 60
    url = path_of(r["url"])
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 2 * 3600)  # two hours later
    player = app.test_client()
    assert player.get(url).status_code == 200
    assert boss.patch("/api/admin/settings", json={"stream_hours": 1}).json["success"]
    assert player.get(url).status_code == 404  # shortening it cuts links already handed out


def test_range_seeks_instead_of_reading_from_the_start(app, two_users, monkeypatch):
    """Under gunicorn (a file wrapper that can't seek) a resumed download used to read the whole
    file up to the offset first: an 8 GB download retried all night at full disk speed."""
    alice, _ = two_users
    fid = upload(alice, "big.bin", MOVIE).json["id"]

    class NoSeek:  # like gunicorn's FileWrapper
        def __init__(self, f, blksize=8192):
            raise AssertionError("the server's file wrapper must not be used: it can't seek")
    r = alice.get(f"/files/{fid}/download", headers={"Range": "bytes=9000-9099"},
                  environ_base={"wsgi.file_wrapper": NoSeek})
    assert r.status_code == 206 and r.data == MOVIE[9000:9100]
