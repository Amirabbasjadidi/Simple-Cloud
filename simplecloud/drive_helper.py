"""Root side of the network drive (SMB): Samba accounts, shares and passwords.

The web app runs unprivileged with NoNewPrivileges, so it cannot run smbpasswd itself. This helper
runs as root, one process per request, started by systemd socket activation
(simplecloud-drive-helper.socket, owned by root:simplecloud, mode 0660). Standard library only,
so it can run with the system python3 as root without importing the app.

Protocol: one JSON line in, one JSON line out ({"ok": true} or {"ok": false, "error": "..."}).
  {"cmd": "sync"}                                    rebuild Samba accounts/shares from the database
  {"cmd": "passwd", "user_id": 7, "password": "..."} set a user's drive password, then sync
As root from a shell:  python3 -I drive_helper.py sync

Every cloud user gets the Linux/Samba account scd<id> (never a name from the database, so nothing
user-chosen reaches useradd); their username is mapped onto it with `username map`, so they sign
in on Windows with their cloud username. Share names come from the username only when it is plain
ASCII; anything else falls back to drive<id>. Files are reached through the FUSE view at
DRIVE_MOUNT/<id>, served as the app's own Linux user (force user).
"""
import json
import os
import re
import sqlite3
import subprocess
import sys

ENV_FILE = os.environ.get("SIMPLECLOUD_ENV_FILE", "/etc/simplecloud.env")
SMB_CONF = "/etc/samba/simplecloud-drive.conf"
SMB_MAP = "/etc/samba/simplecloud-drive.map"
PREFIX = "scd"

# Shared with the web app (drive.py) so both agree on who has a drive. Parameter: default_on (0/1).
ENABLED_WHERE = "disabled = 0 AND COALESCE(drive_enabled, ?) = 1"

_PLAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
_RESERVED = {"global", "homes", "printers", "print$", "ipc$"}


def default_on(db):
    row = db.execute("SELECT value FROM settings WHERE key = 'drive_default'").fetchone()
    return int(bool(row) and row[0] == "all")


def unix_name(user_id):
    return f"{PREFIX}{int(user_id)}"


def _plain(db, user_id, username):
    """Usable as-is for a share and a Windows sign-in name. Samba ignores case, so of two usernames
    that differ only in case the older account keeps the plain name."""
    lower = username.lower()
    return bool(_PLAIN.fullmatch(username)) and lower not in _RESERVED \
        and not lower.startswith((PREFIX, "drive")) \
        and not db.execute("SELECT 1 FROM users WHERE lower(username) = ? AND id < ?", (lower, user_id)).fetchone()


def share_name(db, user_id, username):
    return username if _plain(db, user_id, username) else f"drive{int(user_id)}"


def login_name(db, user_id, username):
    """What to type as the user name on Windows."""
    return username if _plain(db, user_id, username) else unix_name(user_id)


# ---------------------------------------------------------------- root side

def _env():
    env = {}
    with open(ENV_FILE, encoding="utf-8") as f:
        for line in f:
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.rstrip("\n").split("=", 1)
                env[k.strip()] = v.strip()
    return env


def _run(*cmd, data=None):
    r = subprocess.run(cmd, input=data, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


def _samba_accounts():
    out = _run("pdbedit", "-L")
    names = (line.split(":", 1)[0] for line in out.splitlines())
    return {n for n in names if re.fullmatch(PREFIX + r"\d+", n)}


def _ensure_unix_user(name):
    import pwd  # root side only; the web app imports this module on any OS
    try:
        pwd.getpwnam(name)
    except KeyError:
        _run("useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", name)


def _owner(path):
    """The app's Linux user: whoever owns the database. Samba serves the files as that user."""
    import pwd
    return pwd.getpwuid(os.stat(path).st_uid).pw_name


def _write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _db(env):
    return sqlite3.connect(f"file:{env['DATABASE']}?mode=ro", uri=True, timeout=30)


def sync(env):
    db = _db(env)
    try:
        on = default_on(db)
        users = db.execute(f"SELECT id, username FROM users WHERE {ENABLED_WHERE} AND drive_password_at IS NOT NULL",
                           (on,)).fetchall()
        known = {r[0] for r in db.execute("SELECT id FROM users")}
        names = {uid: (share_name(db, uid, u), login_name(db, uid, u)) for uid, u in users}
    finally:
        db.close()
    mount = env["DRIVE_MOUNT"]
    owner = _owner(env["DATABASE"])
    accounts = _samba_accounts()
    live = set()
    shares, mapping = [], []
    for uid, username in users:
        name = unix_name(uid)
        if name not in accounts:  # no password in Samba yet (e.g. Samba reinstalled): wait for one
            continue
        _run("smbpasswd", "-e", name)
        live.add(name)
        share, login = names[uid]
        if login != name:
            mapping.append(f"{name} = {username}\n")
        shares.append(
            f"\n[{share}]\n"
            f"   path = {mount}/{int(uid)}\n"
            f"   valid users = {name}\n"
            f"   force user = {owner}\n"
            f"   force group = {owner}\n"
            "   read only = no\n"
            "   browseable = no\n"
            "   store dos attributes = no\n"
            "   ea support = no\n"
            "   map archive = no\n"
            "   kernel oplocks = no\n"
            # Files also change on the web, which Samba never hears about: no client-side caching.
            "   oplocks = no\n"
            "   level2 oplocks = no\n"
            "   veto files = /Thumbs.db/desktop.ini/.DS_Store/._*/\n"
            "   delete veto files = yes\n")
    for name in accounts - live:
        if int(name[len(PREFIX):]) in known:
            _run("smbpasswd", "-d", name)  # drive turned off: keep the password for when it comes back
        else:  # cloud user deleted
            _run("smbpasswd", "-x", name)
            subprocess.run(["userdel", name], capture_output=True)
    _write(SMB_MAP, "# Generated by Simple Cloud (drive_helper.py). Do not edit.\n" + "".join(mapping))
    _write(SMB_CONF, "# Generated by Simple Cloud (drive_helper.py). Do not edit.\n"
                     f"[global]\n   username map = {SMB_MAP}\n"
                     # Samba 4.22+: else Windows keeps folder listings until it reconnects and misses web changes.
                     "   smb3 directory leases = no\n" + "".join(shares))
    # Connections to shares that no longer exist are closed by the reload.
    subprocess.run(["smbcontrol", "smbd", "reload-config"], capture_output=True)
    return {"ok": True, "shares": len(shares)}


def passwd(env, user_id, password):
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        raise ValueError("bad user id")
    if not isinstance(password, str) or not 0 < len(password) <= 256 or any(c in password for c in "\n\r\0"):
        raise ValueError("bad password")
    db = _db(env)
    try:
        row = db.execute(f"SELECT 1 FROM users WHERE id = ? AND {ENABLED_WHERE}", (user_id, default_on(db))).fetchone()
    finally:
        db.close()
    if not row:
        raise ValueError("the network drive is off for this user")
    name = unix_name(user_id)
    _ensure_unix_user(name)
    _run("smbpasswd", "-s", "-a", name, data=f"{password}\n{password}\n")
    return {"ok": True}


def handle(env, msg):
    cmd = msg.get("cmd")
    if cmd == "sync":
        return sync(env)
    if cmd == "passwd":
        passwd(env, msg.get("user_id"), msg.get("password"))
        return sync(env)
    raise ValueError("unknown command")


def main():
    env = _env()
    if sys.argv[1:] == ["sync"]:
        print(json.dumps(sync(env)))
        return
    line = sys.stdin.readline(65536)
    try:
        reply = handle(env, json.loads(line))
    except Exception as e:  # reported to the app, which shows a generic message and logs this
        print(f"drive helper: {e}", file=sys.stderr)
        reply = {"ok": False, "error": str(e)}
    sys.stdout.write(json.dumps(reply) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
