"""The admin app: a pairing code made after the password (and 2FA code) gives a token that reaches the
admin APIs only; its APK is fetched from GitHub into its own slot."""
import sqlite3
import time

from simplecloud import totp
from test_admin import setup
from test_apps import apk, fake_github
from test_devices import bearer

PASSWORD = "pw-" + "x" * 8  # conftest.add_user's default


def admin_code(client, **extra):
    return client.post("/api/devices/pairing", json={"admin": True, "password": PASSWORD, **extra})


def redeem(app, code, admin=True):
    return app.test_client().post("/api/devices/pair", json={"code": code, "name": "Admin phone", "admin": admin})


def test_admin_code_needs_the_password_and_an_admin(app):
    boss, alice, _ = setup(app)
    assert boss.post("/api/devices/pairing", json={"admin": True, "password": "wrong"}).status_code == 400
    assert admin_code(alice).status_code == 403
    p = admin_code(boss).json
    assert p["admin"] and p["uri"].startswith("simplecloud-admin://pair?server=http")
    normal = boss.post("/api/devices/pairing").json
    assert not normal["admin"] and normal["uri"].startswith("simplecloud://pair")


def test_admin_code_needs_the_2fa_code_once(app):
    boss, _, _ = setup(app)
    secret = totp.new_secret()
    conn = sqlite3.connect(app.config["DATABASE"])
    conn.execute("UPDATE users SET totp_secret = ? WHERE username = 'boss'", (secret,))
    conn.commit()
    assert admin_code(boss).status_code == 400  # password alone is not enough
    code = totp.code_at(secret, int(time.time() // 30))
    assert admin_code(boss, code=code).json["success"]
    assert admin_code(boss, code=code).status_code == 400  # the same code can't be used twice


def test_admin_token_reaches_admin_apis_only(app):
    boss, _, _ = setup(app)
    code = admin_code(boss).json["code"]
    wrong = redeem(app, code, admin=False)  # the normal app can't use an admin code...
    assert wrong.status_code == 400 and wrong.json["wrong_app"]
    r = redeem(app, code)  # ...and the code still works in the admin app
    assert r.status_code == 200 and r.json["device"]["admin"]
    token = r.json["token"]
    phone = app.test_client()
    assert phone.get("/api/me", headers=bearer(token)).json["device"]["admin"]
    assert [u["username"] for u in phone.get("/api/admin/users", headers=bearer(token)).json["users"]] == ["admin", "alice", "boss"]
    assert phone.get("/api/admin/settings", headers=bearer(token)).status_code == 200
    assert phone.get("/api/files", headers=bearer(token)).status_code == 403  # not the files
    assert phone.get("/admin", headers=bearer(token)).status_code == 403  # nor the HTML page
    assert phone.post("/api/devices/pairing", json={}, headers=bearer(token)).status_code == 403
    assert [d["admin"] for d in boss.get("/api/devices").json["devices"]] == [True]

    normal = boss.post("/api/devices/pairing").json["code"]
    assert redeem(app, normal).json["wrong_app"]  # the admin app can't use a normal code
    user_token = redeem(app, normal, admin=False).json["token"]
    assert phone.get("/api/admin/users", headers=bearer(user_token)).status_code == 403

    conn = sqlite3.connect(app.config["DATABASE"])
    conn.execute("UPDATE users SET is_admin = 0 WHERE username = 'boss'")
    conn.commit()
    r = phone.get("/api/admin/users", headers=bearer(token))
    assert r.status_code == 403 and r.json["not_admin"]


def test_admin_apk_from_github(app, monkeypatch):
    boss, alice, _ = setup(app)
    base = "https://github.com/Amirabbasjadidi/Simple-Cloud-Android/releases/download/v1.2.3/"
    user_apk, admin_apk = apk(10203, "1.2.3"), apk(10203, "1.2.3-admin")
    assets = [{"name": n, "browser_download_url": base + n} for n in
              ("simplecloud-admin-1.2.3.apk", "simplecloud-admin-1.2.3.apk.sha256",
               "simplecloud-1.2.3.apk", "simplecloud-1.2.3.apk.sha256")]

    assert boss.get("/api/admin/app/admin").status_code == 404
    fake_github(monkeypatch, user_apk)  # a release without the admin app
    r = boss.post("/api/admin/app/admin/github", json={})
    assert r.status_code == 400 and r.json["error"] == "The latest GitHub release has no APK file."
    calls = fake_github(monkeypatch, admin_apk, assets=assets)
    assert alice.post("/api/admin/app/admin/github", json={}).status_code == 403
    r = boss.post("/api/admin/app/admin/github", json={})
    assert r.json["success"] and r.json["app"]["version_name"] == "1.2.3-admin"
    assert r.json["app"]["download_url"] == "/api/admin/app/admin.apk"
    assert boss.get("/api/admin/app/admin").json["version_name"] == "1.2.3-admin"
    assert calls[-1] == base + "simplecloud-admin-1.2.3.apk"
    assert boss.get("/api/admin/app/admin.apk").data == admin_apk
    assert alice.get("/api/admin/app/admin.apk").status_code == 403
    assert app.test_client().get("/api/admin/app/admin.apk").status_code != 200  # not signed in
    token = redeem(app, admin_code(boss).json["code"]).json["token"]
    assert app.test_client().get("/api/admin/app/admin", headers=bearer(token)).json["version_code"] == 10203

    calls = fake_github(monkeypatch, user_apk, assets=assets)  # the same release: the user app takes the other file
    assert boss.post("/api/admin/app/android/github", json={}).json["app"]["version_name"] == "1.2.3"
    assert calls[-1] == base + "simplecloud-1.2.3.apk"
    assert app.test_client().get("/app/android.apk").data == user_apk
    assert boss.get("/api/admin/app/admin.apk").data == admin_apk
