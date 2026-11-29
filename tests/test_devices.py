import io
import sqlite3
import time

from conftest import add_user, captcha_answer, login, upload


def pair(app, client, name="Pixel 8"):
    """Pairing code from the signed-in web session, redeemed by a fresh (cookie-less) app client."""
    p = client.post("/api/devices/pairing").json
    assert p["uri"].startswith("simplecloud://pair?server=http") and len(p["code"]) == 11  # XXXXX-XXXXX
    r = app.test_client().post("/api/devices/pair", json={"code": p["code"], "name": name, "platform": "android",
                                                          "app_version": "0.1.0"})
    assert r.status_code == 200, r.json
    return r.json["token"], p


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_pair_and_use_file_api(two_users, app):
    alice, _ = two_users
    upload(alice, "a.txt", b"hello")
    token, _ = pair(app, alice)
    phone = app.test_client()
    me = phone.get("/api/me", headers=bearer(token)).json
    assert me["username"] == "alice" and me["device"]["name"] == "Pixel 8" and me["api"] == 1
    files = phone.get("/api/files", headers=bearer(token)).json["files"]
    assert [f["name"] for f in files] == ["a.txt"]
    assert phone.get(files[0]["download_url"], headers=bearer(token)).data == b"hello"
    # chunked upload: the same API as the web, no CSRF token needed
    up = phone.post("/api/uploads", json={"name": "photo.jpg", "size": 3}, headers=bearer(token)).json
    done = phone.put(f"/api/uploads/{up['upload_id']}?offset=0", data=b"abc", headers=bearer(token)).json
    assert done["file"]["name"] == "photo.jpg"
    assert phone.get("/api/version").json == {"name": "Simple Cloud", "api": 1}


def test_code_is_single_use_and_expires(two_users, app, monkeypatch):
    alice, _ = two_users
    p = alice.post("/api/devices/pairing").json
    app_client = app.test_client()
    code = p["code"].replace("-", "").lower()  # typed by hand: case and dashes don't matter
    assert app_client.post("/api/devices/pair", json={"code": code}).status_code == 200
    assert app_client.post("/api/devices/pair", json={"code": code}).status_code == 400
    p2 = alice.post("/api/devices/pairing").json
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 601)
    assert app_client.post("/api/devices/pair", json={"code": p2["code"]}).status_code == 400
    monkeypatch.setattr(time, "time", real)
    p3 = alice.post("/api/devices/pairing").json
    p4 = alice.post("/api/devices/pairing").json  # a new code replaces the unused one
    assert app_client.post("/api/devices/pair", json={"code": p3["code"]}).status_code == 400
    assert app_client.post("/api/devices/pair", json={"code": p4["code"]}).status_code == 200
    assert app.test_client().post("/api/devices/pairing").status_code == 401  # needs a signed-in user


def test_token_scope_and_revoke(two_users, app):
    alice, bob = two_users
    conn = sqlite3.connect(app.config["DATABASE"])
    conn.execute("UPDATE users SET is_admin = 1 WHERE username = 'alice'")
    conn.commit()
    token, _ = pair(app, alice)
    phone = app.test_client()
    # not for admin, account security or device management
    assert phone.get("/api/admin/users", headers=bearer(token)).status_code == 403
    assert phone.post("/api/account/password", json={}, headers=bearer(token)).status_code == 403
    assert phone.get("/api/devices", headers=bearer(token)).status_code == 403
    assert phone.post("/api/devices/pairing", headers=bearer(token)).status_code == 403
    assert phone.get("/api/files", headers=bearer("wrong")).status_code == 401
    devices = alice.get("/api/devices").json["devices"]
    assert devices[0]["name"] == "Pixel 8" and devices[0]["platform"] == "android"
    assert bob.delete(f"/api/devices/{devices[0]['id']}").status_code == 404  # only the owner
    assert alice.delete(f"/api/devices/{devices[0]['id']}").json["success"]
    r = phone.get("/api/files", headers=bearer(token))
    assert r.status_code == 401 and r.json["device_revoked"]


def test_disabled_user_and_deleted_user(two_users, app):
    alice, _ = two_users
    token, _ = pair(app, alice)
    conn = sqlite3.connect(app.config["DATABASE"])
    conn.execute("UPDATE users SET disabled = 1 WHERE username = 'alice'")
    conn.commit()
    r = app.test_client().get("/api/files", headers=bearer(token))
    assert r.status_code == 403 and r.json["account_disabled"] and "device_revoked" not in r.json
    conn.execute("UPDATE users SET disabled = 0 WHERE username = 'alice'")
    conn.commit()
    assert app.test_client().get("/api/files", headers=bearer(token)).status_code == 200  # still paired
    conn.execute("UPDATE users SET disabled = 1 WHERE username = 'alice'")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("DELETE FROM pairing_codes")
    conn.execute("DELETE FROM users WHERE username = 'alice' AND NOT EXISTS (SELECT 1 FROM files WHERE user_id = users.id)")
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 0  # cascade


def test_token_skips_csrf_but_sessions_keep_it(make_app):
    """With CSRF on: a token request needs no CSRF token; a session request without one is refused,
    even when it also carries a (wrong) Authorization header style the browser can't add anyway."""
    app = make_app(WTF_CSRF_ENABLED=True)
    add_user(app, "carol")
    web = app.test_client()
    web.get("/login")
    page = web.get("/login").get_data(as_text=True)
    csrf = page.split('name="csrf-token" content="')[1].split('"')[0]
    assert web.post("/login", json={"username": "carol", "password": "pw-" + "x" * 8,
                                    "captcha": captcha_answer(app, web)}, headers={"X-CSRFToken": csrf}).json["success"]
    assert web.post("/api/folders", json={"name": "x"}).status_code == 400  # session without CSRF token
    p = web.post("/api/devices/pairing", headers={"X-CSRFToken": csrf}).json
    token = app.test_client().post("/api/devices/pair", json={"code": p["code"]}).json["token"]
    phone = app.test_client()
    assert phone.post("/api/folders", json={"name": "Camera"}, headers=bearer(token)).json["success"]
    assert app.test_client().post("/api/devices/pair", json={"code": "x"}).status_code == 400  # public, no CSRF


def test_last_seen_and_events(two_users, app):
    alice, _ = two_users
    token, _ = pair(app, alice)
    app.test_client().get("/api/me", headers=bearer(token))
    d = alice.get("/api/devices").json["devices"][0]
    assert d["last_seen"] and d["last_ip"] == "127.0.0.1"
    conn = sqlite3.connect(app.config["DATABASE"])
    events = [r[0] for r in conn.execute("SELECT event FROM events WHERE username = 'alice'")]
    assert "device_pairing_start" in events and "device_pair" in events


def test_translations_for_apps(app):
    c = app.test_client()
    fa = c.get("/api/i18n/fa").json
    assert fa["This pairing code is invalid or has expired."].startswith("این کد")
    assert c.get("/api/i18n/en").json == {}
    assert c.get("/api/i18n/xx").status_code == 404


def test_device_signs_itself_out(two_users, app):
    """The app's own "disconnect" revokes its token on the server (not just locally)."""
    alice, _ = two_users
    token, _ = pair(app, alice)
    other, _ = pair(app, alice, name="Tablet")
    phone = app.test_client()
    assert phone.delete("/api/devices/me", headers=bearer(token)).json["success"]
    r = phone.get("/api/files", headers=bearer(token))
    assert r.status_code == 401 and r.json["device_revoked"]
    assert phone.get("/api/files", headers=bearer(other)).status_code == 200  # other devices unaffected
    assert [d["name"] for d in alice.get("/api/devices").json["devices"]] == ["Tablet"]
    assert alice.delete("/api/devices/me").status_code == 400  # a browser session has no device
