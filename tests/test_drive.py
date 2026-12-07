import time
import errno
import os
import sqlite3

import pytest

from conftest import add_user, login, upload
from simplecloud import drive, drive_helper
from simplecloud import drive_fs
from simplecloud.drive_fs import DriveFS

if not hasattr(os, "pread"):  # Windows dev machines; the drive itself only runs on Linux
    def _pread(fd, n, off):
        os.lseek(fd, off, 0)
        return os.read(fd, n)

    def _pwrite(fd, data, off):
        os.lseek(fd, off, 0)
        return os.write(fd, data)
    os.pread, os.pwrite = _pread, _pwrite


def sql(app, query, *args):
    conn = sqlite3.connect(app.config["DATABASE"])
    rows = conn.execute(query, args).fetchall()
    conn.commit()
    conn.close()
    return rows


@pytest.fixture
def setup(two_users, app):
    """alice has the drive on, bob doesn't (default: manual)."""
    alice, bob = two_users
    sql(app, "UPDATE users SET drive_enabled = 1 WHERE username = 'alice'")
    uid = sql(app, "SELECT id FROM users WHERE username = 'alice'")[0][0]
    return DriveFS(app), alice, f"/{uid}"


def errno_of(fn, *args):
    with pytest.raises(OSError) as e:
        fn(*args)
    return e.value.errno


def write_file(fs, path, data):
    fh = fs.create(path, 0o644)
    fs.write(path, data, 0, fh)
    fs.release(path, fh)


def read_file(fs, path):
    fh = fs.open(path, os.O_RDONLY)
    try:
        return fs.read(path, 1 << 20, 0, fh)
    finally:
        fs.release(path, fh)


def web_files(client, folder="root"):
    return {f["name"]: f for f in client.get(f"/api/files?folder={folder}").json["files"]}


def test_only_users_with_the_drive_on_are_visible(setup, app):
    fs, alice, home = setup
    bob_id = sql(app, "SELECT id FROM users WHERE username = 'bob'")[0][0]
    assert fs.readdir("/", None)[2:] == [home[1:]]
    assert errno_of(fs.getattr, f"/{bob_id}") == errno.ENOENT
    sql(app, "INSERT INTO settings (key, value) VALUES ('drive_default', 'all')")
    assert fs.getattr(f"/{bob_id}")  # default for everyone now
    sql(app, "UPDATE users SET drive_enabled = 0 WHERE id = ?", bob_id)
    assert errno_of(fs.getattr, f"/{bob_id}") == errno.ENOENT  # per-user choice wins
    sql(app, "UPDATE users SET disabled = 1 WHERE username = 'alice'")
    assert errno_of(fs.readdir, home, None) == errno.ENOENT


def test_listing_and_reading_match_the_web(setup):
    fs, alice, home = setup
    folder = alice.post("/api/folders", json={"name": "عکس‌ها"}).json["folder"]["id"]
    upload(alice, "a.txt", b"hello")
    gone = upload(alice, "gone.txt").json["id"]
    alice.delete(f"/api/files/{gone}")
    assert sorted(fs.readdir(home, None)[2:]) == ["a.txt", "عکس‌ها"]  # trashed file hidden
    assert fs.getattr(home + "/a.txt")["st_size"] == 5
    # dates are seconds (not nanoseconds: Windows showed 1970)
    assert not getattr(fs, "use_ns", False)
    assert abs(fs.getattr(home + "/عکس‌ها")["st_mtime"] - time.time()) < 3600
    assert read_file(fs, home + "/a.txt") == b"hello"
    assert fs.readdir(home + "/عکس‌ها", None) == [".", ".."]
    assert errno_of(fs.getattr, home + "/nope") == errno.ENOENT
    assert errno_of(fs.getattr, home + "/a.txt/x") == errno.ENOTDIR
    assert folder


def test_new_file_lands_on_the_web(setup):
    fs, alice, home = setup
    fs.mkdir(home + "/Docs", 0o755)
    write_file(fs, home + "/Docs/n.txt", b"from windows\n")
    docs = alice.get("/api/files").json["folders"][0]["id"]
    f = web_files(alice, docs)["n.txt"]
    assert f["size"] == 13
    assert alice.get(f["download_url"]).data == b"from windows\n"


def test_overwrite_keeps_the_file_id(setup, app):
    fs, alice, home = setup
    fid = upload(alice, "a.txt", b"old").json["id"]
    old_stored = sql(app, "SELECT stored_name FROM files WHERE id = ?", fid)[0][0]
    fh = fs.open(home + "/a.txt", os.O_RDWR)  # opened for writing but not changed: nothing happens
    fs.release(home + "/a.txt", fh)
    assert sql(app, "SELECT stored_name FROM files WHERE id = ?", fid)[0][0] == old_stored
    fh = fs.open(home + "/a.txt", os.O_WRONLY | os.O_TRUNC)
    fs.write(home + "/a.txt", b"brand new", 0, fh)
    assert read_file(fs, home + "/a.txt") == b"brand new"  # visible while still open
    fs.release(home + "/a.txt", fh)
    f = web_files(alice)["a.txt"]
    assert f["id"] == fid and f["size"] == 9
    assert alice.get(f["download_url"]).data == b"brand new"
    assert not os.path.exists(os.path.join(app.config["UPLOAD_FOLDER"], old_stored))


def test_partial_write_keeps_the_rest(setup):
    fs, alice, home = setup
    upload(alice, "a.txt", b"0123456789")
    fh = fs.open(home + "/a.txt", os.O_RDWR)
    fs.write(home + "/a.txt", b"AB", 3, fh)
    fs.release(home + "/a.txt", fh)
    assert read_file(fs, home + "/a.txt") == b"012AB56789"


def test_quota_is_enforced_while_writing(setup, app):
    fs, alice, home = setup
    sql(app, "UPDATE users SET quota_bytes = 10 WHERE username = 'alice'")
    fh = fs.create(home + "/big.bin", 0o644)
    assert errno_of(fs.write, home + "/big.bin", b"x" * 11, 0, fh) == errno.ENOSPC
    fs.write(home + "/big.bin", b"x" * 10, 0, fh)
    fs.release(home + "/big.bin", fh)
    assert web_files(alice)["big.bin"]["size"] == 10


def test_delete_goes_to_the_trash_but_temp_files_go_for_good(setup):
    fs, alice, home = setup
    upload(alice, "keep.txt")
    upload(alice, "~$keep.docx")
    fs.unlink(home + "/keep.txt")
    fs.unlink(home + "/~$keep.docx")
    assert web_files(alice) == {}
    assert [f["name"] for f in alice.get("/api/trash").json["files"]] == ["keep.txt"]


def test_office_save_pattern(setup):
    fs, alice, home = setup
    fid = upload(alice, "doc.docx", b"v1").json["id"]
    write_file(fs, home + "/~WRD0001.tmp", b"v2")
    fs.rename(home + "/doc.docx", home + "/~WRL0001.tmp")
    fs.rename(home + "/~WRD0001.tmp", home + "/doc.docx")
    fs.unlink(home + "/~WRL0001.tmp")
    files = web_files(alice)
    assert list(files) == ["doc.docx"] and files["doc.docx"]["id"] != fid
    assert alice.get(files["doc.docx"]["download_url"]).data == b"v2"
    assert alice.get("/api/trash").json["files"] == []


@pytest.mark.parametrize("park_original", [True, False])
def test_word_saves_while_the_document_is_open(setup, park_original, monkeypatch):
    """Word keeps the document open (read/write) and its ~$ lock file while saving through an
    8-hex-digit .tmp file: either parking the original as ~WRL….tmp first, or renaming straight over it."""
    fs, alice, home = setup
    if os.name == "nt":  # Linux deletes a file that is still open; Windows (tests only) refuses
        real = drive_fs.storage.remove_quietly

        def remove(path):
            try:
                real(path)
            except PermissionError:
                pass
        monkeypatch.setattr(drive_fs.storage, "remove_quietly", remove)
    fid = upload(alice, "doc.docx", b"v1").json["id"]
    doc = fs.open(home + "/doc.docx", os.O_RDWR)
    assert fs.read(home + "/doc.docx", 100, 0, doc) == b"v1"
    lock = fs.create(home + "/~$doc.docx", 0o644)
    fs.write(home + "/~$doc.docx", b"owner", 0, lock)
    write_file(fs, home + "/E460C5EE.tmp", b"v2")
    if park_original:
        fs.rename(home + "/doc.docx", home + "/~WRL0001.tmp")
        fs.rename(home + "/E460C5EE.tmp", home + "/doc.docx")
        fs.unlink(home + "/~WRL0001.tmp")
    else:
        fs.rename(home + "/E460C5EE.tmp", home + "/doc.docx")
    assert read_file(fs, home + "/doc.docx") == b"v2"
    assert fs.read(home + "/doc.docx", 100, 0, doc) == b"v1"  # Word's old handle still sees the old file
    fs.release(home + "/doc.docx", doc)
    fs.release(home + "/~$doc.docx", lock)
    fs.unlink(home + "/~$doc.docx")
    files = web_files(alice)
    assert list(files) == ["doc.docx"] and files["doc.docx"]["id"] != fid
    assert alice.get(files["doc.docx"]["download_url"]).data == b"v2"
    assert sorted(fs.readdir(home, None)[2:]) == ["doc.docx"]
    # parked as ~WRL….tmp, the old version goes for good; replaced by a plain rename, it goes to the trash
    trash = [f["name"] for f in alice.get("/api/trash").json["files"]]
    assert trash == ([] if park_original else ["doc.docx"])


def test_rename_over_an_existing_file_trashes_it(setup):
    fs, alice, home = setup
    upload(alice, "a.txt", b"a")
    upload(alice, "b.txt", b"b")
    fs.rename(home + "/a.txt", home + "/b.txt")
    files = web_files(alice)
    assert list(files) == ["b.txt"] and alice.get(files["b.txt"]["download_url"]).data == b"a"
    assert [f["name"] for f in alice.get("/api/trash").json["files"]] == ["b.txt"]


def test_folders_move_rename_and_cycles(setup):
    fs, alice, home = setup
    fs.mkdir(home + "/A", 0o755)
    fs.mkdir(home + "/A/B", 0o755)
    assert errno_of(fs.mkdir, home + "/A", 0o755) == errno.EEXIST
    assert errno_of(fs.rename, home + "/A", home + "/A/B/A") == errno.EINVAL
    fs.rename(home + "/A/B", home + "/C")
    assert sorted(fs.readdir(home, None)[2:]) == ["A", "C"]
    write_file(fs, home + "/C/x.txt", b"x")
    fs.rename(home + "/C/x.txt", home + "/A/y.txt")
    assert fs.readdir(home + "/A", None)[2:] == ["y.txt"]
    assert errno_of(fs.rmdir, home + "/A") == errno.ENOTEMPTY
    fs.rmdir(home + "/C")
    assert sorted(fs.readdir(home, None)[2:]) == ["A"]


def test_writes_outside_a_folder_are_refused(setup):
    fs, _, home = setup
    assert errno_of(fs.create, "/x.txt", 0o644) == errno.EACCES
    assert errno_of(fs.mkdir, "/99", 0o755) == errno.EACCES
    assert errno_of(fs.create, "/99/x.txt", 0o644) == errno.ENOENT  # no such user
    assert errno_of(fs.create, home + "/a\x01b", 0o644) == errno.EINVAL  # name the web would clean up


# ---------------------------------------------------------------- web side


def test_names_for_windows(app):
    a = add_user(app, "Amir")
    b = add_user(app, "amir")  # differs only in case: Samba can't tell them apart
    c = add_user(app, "علی")
    d = add_user(app, "homes")
    with app.app_context():
        from simplecloud.db import get_db
        db = get_db()
        assert drive_helper.share_name(db, a, "Amir") == "Amir" == drive_helper.login_name(db, a, "Amir")
        assert drive_helper.share_name(db, b, "amir") == f"drive{b}"
        assert drive_helper.login_name(db, b, "amir") == f"scd{b}"
        assert drive_helper.share_name(db, c, "علی") == f"drive{c}"
        assert drive_helper.share_name(db, d, "homes") == f"drive{d}"


@pytest.fixture
def helper(monkeypatch):
    calls = []

    def fake(message, timeout=60):
        calls.append(message)
        if message.get("password") == "fail-" + "x" * 8:
            raise drive.DriveError("boom")
        return {"ok": True}
    monkeypatch.setattr(drive, "call_helper", fake)
    return calls


def test_drive_password(make_app, helper):
    app = make_app(DRIVE_SOCKET="/run/test.sock")
    add_user(app, "alice")
    c = app.test_client()
    login(app, c, "alice")
    assert c.get("/api/drive").json == {"available": True, "enabled": False}
    new = "drive-" + "x" * 8
    assert c.post("/api/drive/password", json={"current_password": "pw-" + "x" * 8, "password": new}).status_code == 403
    sql(app, "INSERT INTO settings (key, value) VALUES ('drive_default', 'all')")
    info = c.get("/api/drive").json
    assert info["enabled"] and not info["password_set"] and info["address"] == "\\\\localhost\\alice"
    assert c.post("/api/drive/password", json={"current_password": "wrong", "password": new}).status_code == 400
    assert c.post("/api/drive/password", json={"current_password": "pw-" + "x" * 8, "password": "short"}).status_code == 400
    assert c.post("/api/drive/password", json={"current_password": "pw-" + "x" * 8, "password": new}).json["success"]
    assert helper[-1]["cmd"] == "passwd" and helper[-1]["password"] == new
    assert c.get("/api/drive").json["password_set"]
    # The helper failed: the account must not claim a password Samba doesn't have.
    sql(app, "UPDATE users SET drive_password_at = NULL")
    r = c.post("/api/drive/password", json={"current_password": "pw-" + "x" * 8, "password": "fail-" + "x" * 8})
    assert r.status_code == 503 and not c.get("/api/drive").json["password_set"]


def test_drive_off_without_socket(two_users):
    alice, _ = two_users
    assert alice.get("/api/drive").json == {"available": False, "enabled": False}


def test_admin_controls(make_app, helper):
    app = make_app(DRIVE_SOCKET="/run/test.sock")
    add_user(app, "admin2")
    sql(app, "UPDATE users SET is_admin = 1 WHERE username = 'admin2'")
    bob = add_user(app, "bob")
    c = app.test_client()
    login(app, c, "admin2")
    drive_of = lambda: {u["username"]: u["drive_enabled"] for u in c.get("/api/admin/users").json["users"]}
    assert c.get("/api/admin/settings").json["drive_default"] == "manual"
    assert drive_of()["bob"] is False
    assert c.patch("/api/admin/settings", json={"drive_default": "all"}).json["success"]
    assert drive_of()["bob"] is True and helper[-1] == {"cmd": "sync"}
    assert c.patch(f"/api/admin/users/{bob}", json={"drive_enabled": False}).json["success"]
    assert drive_of()["bob"] is False  # turned off for bob only
    assert c.patch("/api/admin/settings", json={"drive_default": "nope"}).status_code == 400
    n = len(helper)
    assert c.delete(f"/api/admin/users/{bob}", json={}).json["success"]
    assert len(helper) == n + 1  # Samba forgets deleted users


def test_helper_sync_writes_samba_config(app, tmp_path, monkeypatch):
    sql(app, "INSERT INTO settings (key, value) VALUES ('drive_default', 'all')")
    ok = add_user(app, "amir")
    odd = add_user(app, "x]\n[global]\npath=/")  # must never reach smb.conf as-is
    off = add_user(app, "off")
    sql(app, "UPDATE users SET drive_password_at = 1")
    sql(app, "UPDATE users SET drive_enabled = 0 WHERE id = ?", off)
    gone = 999
    calls = []

    def run(*cmd, data=None):
        calls.append(cmd)
        if cmd[0] == "pdbedit":
            return "".join(f"scd{i}:1000:\n" for i in (ok, odd, off, gone)) + "someone:1001:\n"
        return ""
    monkeypatch.setattr(drive_helper, "_run", run)
    monkeypatch.setattr(drive_helper, "_owner", lambda path: "simplecloud")
    monkeypatch.setattr(drive_helper.subprocess, "run", lambda *a, **k: calls.append(a[0]))
    monkeypatch.setattr(drive_helper, "SMB_CONF", str(tmp_path / "drive.conf"))
    monkeypatch.setattr(drive_helper, "SMB_MAP", str(tmp_path / "drive.map"))
    env = {"DATABASE": app.config["DATABASE"], "DRIVE_MOUNT": "/srv/drive"}
    assert drive_helper.sync(env) == {"ok": True, "shares": 2}
    conf = (tmp_path / "drive.conf").read_text()
    assert "[amir]\n   path = /srv/drive/%d\n   valid users = scd%d\n" % (ok, ok) in conf
    assert f"[drive{odd}]" in conf and "x]" not in conf and conf.count("[global]") == 1
    assert "force user = simplecloud" in conf
    # web changes must show in Windows: no cached folder listings or file contents
    assert "smb3 directory leases = no" in conf and "   oplocks = no" in conf
    # amir signs in as "amir"; the odd name signs in as scd<id> and never reaches the map either
    assert (tmp_path / "drive.map").read_text().splitlines()[1:] == [f"scd{ok} = amir"]
    assert ("smbpasswd", "-d", f"scd{off}") in calls  # turned off: disabled, password kept
    assert ("smbpasswd", "-x", f"scd{gone}") in calls and ["userdel", f"scd{gone}"] in calls  # deleted user
    assert not any("someone" in str(c) for c in calls)  # accounts that aren't ours are left alone
