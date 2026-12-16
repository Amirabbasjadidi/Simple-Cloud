"""Apps (the Android app): pair a device with a QR code, then call the API with a per-device token.

Pairing: the signed-in user asks for a pairing code (POST /api/devices/pairing); the settings page
shows it as a QR code holding simplecloud://pair?server=<url>&code=<code>. The app sends the code to
POST /api/devices/pair within PAIRING_SECONDS and receives a token. No password, captcha or 2FA code
ever reaches the app; each token is revocable on its own. Codes and tokens are stored only as
SHA-256 hashes.

Token requests (Authorization: Bearer <token>) skip CSRF (a browser never sends that header on its
own, so a forged cross-site request can't carry it), never use the session cookie, and reach only the
file APIs: not the admin area, account security or device management.

The admin app pairs the same way, with a code an admin makes after typing the password again (and the
2FA code, if on). Its token reaches the admin APIs only, not the files, and stops working if the
account is no longer an admin. Each kind of code works only in its own app.

The API for apps is documented in docs/api.md.
"""
import hashlib
import logging
import secrets
import time
from urllib.parse import quote

from flask import Blueprint, current_app, g, jsonify, request
from flask_login import current_user, login_required
from werkzeug.security import check_password_hash

from . import csrf, i18n, limiter, quota, storage, totp
from .auth import User
from .db import get_db
from .events import log_event

bp = Blueprint("devices", __name__)

API_VERSION = 1
PAIRING_SECONDS = 600
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L: typed by hand if the camera fails
CODE_LENGTH = 10
LAST_SEEN_EVERY = 60  # seconds between last_seen writes for one device
# What a device token may reach: blueprints, plus single endpoints of other blueprints.
TOKEN_BLUEPRINTS = {"files", "uploads", "shares", "trash", "zips", "thumbs", "upload_links", "jobs"}
TOKEN_ENDPOINTS = {"devices.me", "devices.version", "devices.translations", "devices.sign_out_self",
                   "apps.android_info", "apps.android_apk", "apps.download_page"}
# An admin app's token: the admin blueprint's APIs (not its HTML page) and these.
ADMIN_TOKEN_ENDPOINTS = {"devices.me", "devices.version", "devices.translations", "devices.sign_out_self"}


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _normalize_code(code):
    return "".join(ch for ch in str(code or "").upper() if ch in CODE_ALPHABET)


def authenticate_request():
    """before_request: a Bearer token signs the request in as its device's user; otherwise the
    normal session applies and so does CSRF."""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        if current_app.config["WTF_CSRF_ENABLED"]:
            csrf.protect(apply_exemptions=True)
        return None
    db = get_db()
    row = db.execute("SELECT d.id AS device_id, d.name AS device_name, d.last_seen, d.admin AS admin_device, u.* "
                     "FROM devices d "
                     "JOIN users u ON u.id = d.user_id WHERE d.token_hash = ?",
                     (_hash(header[7:].strip()),)).fetchone()
    if row is None:
        return jsonify(success=False, error="This device was signed out. Pair it again.", device_revoked=True), 401
    if row["disabled"]:  # the device is still paired: it works again if an admin re-enables the account
        return jsonify(success=False, error="This account is disabled. Contact the administrator.",
                       account_disabled=True), 403
    if row["admin_device"]:
        if not row["is_admin"]:
            return jsonify(success=False, error="This account is no longer an admin.", not_admin=True), 403
        allowed = (request.blueprint == "admin" and request.endpoint != "admin.admin_page") or \
            request.endpoint in ADMIN_TOKEN_ENDPOINTS
    else:
        allowed = request.blueprint in TOKEN_BLUEPRINTS or request.endpoint in TOKEN_ENDPOINTS
    if not allowed:
        return jsonify(success=False, error="Not available to apps."), 403
    g._login_user = User(row)  # flask-login's current_user; the session cookie is not touched
    g.device = {"id": row["device_id"], "name": row["device_name"], "admin": bool(row["admin_device"])}
    now = time.time()
    if not row["last_seen"] or now - row["last_seen"] > LAST_SEEN_EVERY:
        db.execute("UPDATE devices SET last_seen = ?, last_ip = ? WHERE id = ?", (now, request.remote_addr, row["device_id"]))
        db.commit()
    return None


def device_json(r):
    return {"id": r["id"], "name": r["name"], "platform": r["platform"], "app_version": r["app_version"],
            "created_at": r["created_at"], "last_seen": r["last_seen"], "last_ip": r["last_ip"],
            "admin": bool(r["admin"])}


@bp.route("/api/version")
def version():
    """Unauthenticated: lets an app check that an address is a Simple Cloud server it can talk to."""
    return jsonify(name="Simple Cloud", api=API_VERSION)


@bp.route("/api/i18n/<lang>")
def translations(lang):
    """The web interface's translation catalog (English text -> translation), so an app can show
    the server's English error messages in the user's language. English needs none ({})."""
    if lang not in i18n.LANGUAGES:
        return jsonify(success=False, error="Unknown language."), 404
    resp = jsonify(i18n.catalog(lang))
    resp.cache_control.max_age = 3600
    return resp


@bp.route("/api/me")
@login_required
def me():
    return jsonify(username=current_user.username, is_admin=current_user.is_admin,
                   usage=quota.usage(get_db(), current_user.id), device=g.get("device"), api=API_VERSION)


@bp.route("/api/devices/me", methods=["DELETE"])
@login_required
def sign_out_self():
    """The app's own "disconnect": the device signs itself out with its token. Only a device token
    can do this (a browser session has no device); the website signs devices out by id."""
    device = g.get("device")
    if device is None:
        return jsonify(success=False, error="Only an app can sign itself out."), 400
    db = get_db()
    db.execute("DELETE FROM devices WHERE id = ?", (device["id"],))
    db.commit()
    log_event("device_signout", user=current_user.username, device_id=device["id"], name=device["name"])
    return jsonify(success=True)


# ---------------------------------------------------------------- web side (session only)

@bp.route("/api/devices")
@login_required
def list_devices():
    rows = get_db().execute("SELECT * FROM devices WHERE user_id = ? ORDER BY created_at DESC",
                            (current_user.id,)).fetchall()
    return jsonify(devices=[device_json(r) for r in rows])


@bp.route("/api/devices/pairing", methods=["POST"])
@login_required
@limiter.limit("20 per minute")
def create_pairing():
    """A new single-use pairing code for the signed-in user (replaces any earlier unused one).
    {admin: true, password, code}: a code for the admin app; admins only, after the password and
    the 2FA code (if 2FA is on) are checked again."""
    data = request.get_json(silent=True) or {}
    admin = bool(data.get("admin"))
    db = get_db()
    if admin:
        if not current_user.is_admin:
            return jsonify(success=False, error="Admins only."), 403
        row = db.execute("SELECT * FROM users WHERE id = ?", (current_user.id,)).fetchone()
        ok = check_password_hash(row["password"], str(data.get("password") or ""))
        if ok and row["totp_secret"]:
            step = totp.verify(row["totp_secret"], data.get("code"), row["totp_last_step"])
            # Claimed atomically, as at sign-in: the same code can't be used twice.
            ok = step is not None and db.execute("UPDATE users SET totp_last_step = ? WHERE id = ? AND "
                                                 "totp_last_step < ?", (step, row["id"], step)).rowcount == 1
            db.commit()
        if not ok:
            log_event("device_admin_pairing_failed", logging.WARNING, user=current_user.username)
            return jsonify(success=False, error="Wrong password or code."), 400
    now = time.time()
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    db.execute("DELETE FROM pairing_codes WHERE user_id = ? OR expires_at <= ?", (current_user.id, now))
    db.execute("INSERT INTO pairing_codes (code_hash, user_id, created_at, expires_at, admin) VALUES (?, ?, ?, ?, ?)",
               (_hash(code), current_user.id, now, now + PAIRING_SECONDS, int(admin)))
    db.commit()
    server = request.url_root.rstrip("/")
    log_event("device_admin_pairing_start" if admin else "device_pairing_start", user=current_user.username)
    scheme = "simplecloud-admin" if admin else "simplecloud"
    return jsonify(success=True, code=f"{code[:5]}-{code[5:]}", server=server, expires_at=now + PAIRING_SECONDS,
                   admin=admin, uri=f"{scheme}://pair?server={quote(server, safe='')}&code={code}")


@bp.route("/api/devices/<int:device_id>", methods=["DELETE"])
@login_required
def revoke_device(device_id):
    db = get_db()
    row = db.execute("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, current_user.id)).fetchone()
    if row is None:
        return jsonify(success=False, error="Device not found."), 404
    db.execute("DELETE FROM devices WHERE id = ?", (device_id,))
    db.commit()
    log_event("device_revoke", user=current_user.username, device_id=device_id, name=row["name"])
    return jsonify(success=True)


# ---------------------------------------------------------------- app side (no session)

@bp.route("/api/devices/pair", methods=["POST"])
@csrf.exempt  # the app has no session to hold a CSRF token; the single-use code is the protection
@limiter.limit("10 per minute")
def pair():
    """{code, name, platform, app_version, admin} -> {token, device, user}. The code works once, and
    only in its own app: admin true (the admin app) needs a code made for it, false a normal one."""
    data = request.get_json(silent=True) or {}
    admin = bool(data.get("admin"))
    code = _normalize_code(data.get("code"))
    name = storage.clean_name(data.get("name"), default="Android")[:60]
    platform = storage.clean_name(data.get("platform"), default="")[:20] or None
    app_version = storage.clean_name(data.get("app_version"), default="")[:20] or None
    db = get_db()
    now = time.time()
    token = secrets.token_urlsafe(32)
    try:
        db.execute("BEGIN IMMEDIATE")  # the code is checked and used up atomically across workers
        row = db.execute("SELECT p.user_id, p.admin, u.username, u.is_admin FROM pairing_codes p "
                         "JOIN users u ON u.id = p.user_id WHERE p.code_hash = ? AND p.expires_at > ? AND u.disabled = 0",
                         (_hash(code), now)).fetchone() if len(code) == CODE_LENGTH else None
        if row is None or (row["admin"] and not row["is_admin"]):
            db.rollback()
            log_event("device_pair_failed", admin_app=admin)
            return jsonify(success=False, error="This pairing code is invalid or has expired."), 400
        if bool(row["admin"]) != admin:  # the code stays valid for the right app
            db.rollback()
            log_event("device_pair_failed", user=row["username"], admin_app=admin, reason="wrong_app")
            return jsonify(success=False, wrong_app=True, error="This code is for the admin app." if row["admin"] else
                           "This code is for the Simple Cloud app, not the admin app."), 400
        db.execute("DELETE FROM pairing_codes WHERE code_hash = ?", (_hash(code),))
        cur = db.execute("INSERT INTO devices (user_id, name, token_hash, platform, app_version, created_at, last_seen, "
                         "last_ip, admin) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (row["user_id"], name, _hash(token), platform, app_version, now, now, request.remote_addr,
                          int(admin)))
        db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise
    log_event("device_pair", user=row["username"], device_id=cur.lastrowid, name=name, platform=platform,
              app_version=app_version, admin_app=admin)
    return jsonify(success=True, token=token, api=API_VERSION, device={"id": cur.lastrowid, "name": name, "admin": admin},
                   user={"username": row["username"], "is_admin": bool(row["is_admin"])})
