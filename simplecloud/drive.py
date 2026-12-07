"""Network drive (SMB), web side: who has it, the user's drive password, and keeping Samba in sync.

Windows maps \\\\<server>\\<share> and signs in with the user's own drive password, set on the
Settings page and separate from the sign-in password (Windows can't ask for a 2FA code). The
files are served from the FUSE view in drive_fs.py; Samba accounts and shares are managed by
the root helper (drive_helper.py), reached over DRIVE_SOCKET. Without DRIVE_SOCKET (not installed
with --network-drive, or in development) the feature is simply off.

The admin picks the default for everyone (setting drive_default: "all" or "manual"); a per-user
choice (users.drive_enabled) overrides it either way.
"""
import json
import logging
import socket
import time

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user, login_required
from werkzeug.security import check_password_hash

from . import limiter, users
from .db import get_db
from .drive_helper import ENABLED_WHERE, default_on, login_name, share_name
from .events import log_event

bp = Blueprint("drive", __name__)


class DriveError(Exception):
    pass


def available():
    return bool(current_app.config["DRIVE_SOCKET"])


def is_enabled(db, user_id):
    return db.execute(f"SELECT 1 FROM users WHERE id = ? AND {ENABLED_WHERE}", (user_id, default_on(db))).fetchone() \
        is not None


def call_helper(message, timeout=60):
    """Send one request to the root helper; returns its reply or raises DriveError."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(current_app.config["DRIVE_SOCKET"])
            s.sendall(json.dumps(message).encode() + b"\n")
            reply = s.makefile("rb").readline(65536)
        reply = json.loads(reply)
    except (OSError, ValueError, AttributeError) as e:  # AttributeError: no AF_UNIX (Windows dev box)
        raise DriveError(f"network drive helper unreachable: {e}") from e
    if not reply.get("ok"):
        raise DriveError(reply.get("error") or "network drive helper failed")
    return reply


def sync():
    """Bring Samba up to date after a change (user enabled/disabled/deleted, admin setting...).
    Never fails the caller: the web change is done; Samba catches up on the next sync."""
    if not available():
        return
    try:
        call_helper({"cmd": "sync"})
    except DriveError:
        current_app.logger.warning("network drive: sync failed", exc_info=True)


@bp.route("/api/drive")
@login_required
def status():
    db = get_db()
    row = db.execute("SELECT id, username, drive_password_at FROM users WHERE id = ?", (current_user.id,)).fetchone()
    enabled = available() and is_enabled(db, current_user.id)
    info = {"available": available(), "enabled": enabled}
    if enabled:
        host = request.host.split(":")[0]
        share = share_name(db, row["id"], row["username"])
        info.update(password_set=row["drive_password_at"] is not None, password_set_at=row["drive_password_at"],
                    address=f"\\\\{host}\\{share}", login=login_name(db, row["id"], row["username"]))
    return jsonify(info)


@bp.route("/api/drive/password", methods=["POST"])
@login_required
@limiter.limit("10 per minute")
def set_password():
    data = request.get_json(silent=True) or {}
    current, new = str(data.get("current_password") or ""), str(data.get("password") or "")
    db = get_db()
    if not (available() and is_enabled(db, current_user.id)):
        return jsonify(success=False, error="The network drive is not available for your account."), 403
    row = db.execute("SELECT password, drive_password_at FROM users WHERE id = ?", (current_user.id,)).fetchone()
    if not check_password_hash(row["password"], current):
        log_event("drive_password_failed", logging.WARNING, user=current_user.username)
        return jsonify(success=False, error="Current password is incorrect."), 400
    try:
        users.validate_password(new)
    except users.UserError as e:
        return jsonify(success=False, error=str(e)), 400
    if len(new) > 256 or any(c in new for c in "\r\n\0"):
        return jsonify(success=False, error="This password cannot be used for the network drive."), 400
    db.execute("UPDATE users SET drive_password_at = ? WHERE id = ?", (time.time(), current_user.id))
    db.commit()  # before the helper call: its sync reads who has a password
    try:
        call_helper({"cmd": "passwd", "user_id": current_user.id, "password": new})
    except DriveError:
        db.execute("UPDATE users SET drive_password_at = ? WHERE id = ?", (row["drive_password_at"], current_user.id))
        db.commit()
        current_app.logger.exception("network drive: setting the password failed")
        return jsonify(success=False, error="The network drive could not be updated. Try again later."), 503
    log_event("drive_password_set", user=current_user.username)
    return jsonify(success=True)
