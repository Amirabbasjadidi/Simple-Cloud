import functools
import json
import os
import re
import secrets

from flask import Blueprint, abort, current_app, jsonify, render_template, request, send_file
from flask_login import current_user, login_required

from . import apps, drive, drive_helper, quota, system, users
from .db import get_db, get_setting, set_setting
from .events import log_event
from .files import STREAM_HOURS_MAX, stream_hours

bp = Blueprint("admin", __name__)


def admin_required(view):
    @functools.wraps(view)
    @login_required
    def wrapper(*args, **kwargs):
        if not current_user.is_admin:
            abort(404)  # don't reveal the admin area
        return view(*args, **kwargs)
    return wrapper


def admin_api(view):
    """For the dashboard APIs: a signed-in non-admin gets 403 (JSON), not the 404 of the pages."""
    @functools.wraps(view)
    @login_required
    def wrapper(*args, **kwargs):
        if not current_user.is_admin:
            return jsonify(success=False, error="Admins only."), 403
        return view(*args, **kwargs)
    return wrapper


def _user_or_404(user_id):
    row = get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        abort(404)
    return row


def _other_active_admins(db, user_id):
    return db.execute("SELECT COUNT(*) FROM users WHERE is_admin = 1 AND disabled = 0 AND id != ?",
                      (user_id,)).fetchone()[0]


def _quota(data):
    mb = data.get("quota_mb")
    if mb in (None, "", 0, "0"):
        return None
    try:
        mb = int(mb)
    except (TypeError, ValueError):
        raise users.UserError("Quota must be a whole number of MB.")
    if mb < 0:
        raise users.UserError("Quota must be a whole number of MB.")
    return mb * 1024 * 1024


@bp.route("/admin")
@admin_required
def admin_page():
    return render_template("admin.html")


@bp.route("/api/admin/users")
@admin_required
def list_users():
    db = get_db()
    rows = db.execute(
        "SELECT u.*, COUNT(f.id) AS file_count, COALESCE(SUM(f.size), 0) AS used_bytes "
        "FROM users u LEFT JOIN files f ON f.user_id = u.id GROUP BY u.id ORDER BY u.username COLLATE NOCASE"
    ).fetchall()
    drive_on = bool(drive_helper.default_on(db))
    return jsonify(users=[{
        "id": r["id"], "username": r["username"], "is_admin": bool(r["is_admin"]),
        "disabled": bool(r["disabled"]), "quota_bytes": r["quota_bytes"], "used_bytes": r["used_bytes"],
        "file_count": r["file_count"], "totp_enabled": bool(r["totp_secret"]),
        "must_change_password": bool(r["must_change_password"]), "is_self": r["id"] == current_user.id,
        "fetch_unlimited": bool(r["fetch_unlimited"]),
        # Network drive: on for this user (their own setting, or the admin's default when they have none).
        "drive_enabled": bool(r["drive_enabled"]) if r["drive_enabled"] is not None else drive_on,
        "drive_password_set": r["drive_password_at"] is not None,
    } for r in rows])


@bp.route("/api/admin/users", methods=["POST"])
@admin_required
def create_user():
    data = request.get_json(silent=True) or {}
    try:
        quota = _quota(data)
        uid = users.create_user(get_db(), str(data.get("username") or ""), str(data.get("password") or ""),
                                is_admin=bool(data.get("is_admin")), quota_bytes=quota)
    except users.UserError as e:
        return jsonify(success=False, error=str(e)), 400
    if data.get("must_change_password", True):
        get_db().execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (uid,))
        get_db().commit()
    log_event("admin_create_user", admin=current_user.username, user=data.get("username"))
    return jsonify(success=True, id=uid)


@bp.route("/api/admin/users/<int:user_id>", methods=["PATCH"])
@admin_required
def update_user(user_id):
    db = get_db()
    user = _user_or_404(user_id)
    data = request.get_json(silent=True) or {}
    is_self = user_id == current_user.id
    result = {"success": True}
    try:
        if "disabled" in data:
            disabled = bool(data["disabled"])
            if disabled and is_self:
                raise users.UserError("You cannot disable your own account.")
            if disabled and user["is_admin"] and not _other_active_admins(db, user_id):
                raise users.UserError("Cannot disable the last active admin.")
            db.execute("UPDATE users SET disabled = ?, session_version = session_version + ? WHERE id = ?",
                       (int(disabled), int(disabled), user_id))
        if "is_admin" in data:
            make_admin = bool(data["is_admin"])
            if not make_admin and is_self:
                raise users.UserError("You cannot remove your own admin role.")
            if not make_admin and not _other_active_admins(db, user_id):
                raise users.UserError("Cannot remove the last admin.")
            db.execute("UPDATE users SET is_admin = ? WHERE id = ?", (int(make_admin), user_id))
        if "quota_mb" in data:
            db.execute("UPDATE users SET quota_bytes = ? WHERE id = ?", (_quota(data), user_id))
        if "fetch_unlimited" in data:
            db.execute("UPDATE users SET fetch_unlimited = ? WHERE id = ?", (int(bool(data["fetch_unlimited"])), user_id))
        if "drive_enabled" in data:
            db.execute("UPDATE users SET drive_enabled = ? WHERE id = ?", (int(bool(data["drive_enabled"])), user_id))
        if data.get("reset_2fa"):
            db.execute("UPDATE users SET totp_secret = NULL, totp_pending_secret = NULL WHERE id = ?", (user_id,))
        db.commit()
        if data.get("reset_password"):
            temp = secrets.token_urlsafe(12)
            users.set_password(db, user_id, temp, must_change=True)
            result["temporary_password"] = temp  # shown once to the admin
    except users.UserError as e:
        db.rollback()
        return jsonify(success=False, error=str(e)), 400
    if "disabled" in data or "drive_enabled" in data:
        drive.sync()
    changes = sorted(k for k in data if k != "reset_password") + (["reset_password"] if data.get("reset_password") else [])
    log_event("admin_update_user", admin=current_user.username, user=user["username"], changes=",".join(changes))
    return jsonify(result)


@bp.route("/api/admin/users/<int:user_id>", methods=["DELETE"])
@admin_required
def delete_user(user_id):
    db = get_db()
    user = _user_or_404(user_id)
    data = request.get_json(silent=True) or {}
    if user_id == current_user.id:
        return jsonify(success=False, error="You cannot delete your own account."), 400
    if user["is_admin"] and not _other_active_admins(db, user_id):
        return jsonify(success=False, error="Cannot delete the last admin."), 400
    has_files = db.execute("SELECT 1 FROM files WHERE user_id = ? LIMIT 1", (user_id,)).fetchone()
    action = data.get("files") if has_files else None  # nothing to transfer: ignore files/to/new_user
    target = new_user = None
    if action == "transfer":
        spec = data.get("new_user")
        if isinstance(spec, dict):
            new_user = {"username": str(spec.get("username") or ""), "password": str(spec.get("password") or ""),
                        "must_change": bool(spec.get("must_change_password", True))}
        else:
            to = str(data.get("to") or "").strip()
            if not to:
                return jsonify(success=False, error="Choose a user to receive the files."), 400
            target = db.execute("SELECT * FROM users WHERE username = ?", (to,)).fetchone()
            if target is None:
                return jsonify(success=False, error="The user to receive the files does not exist."), 400
    try:
        count = users.delete_user(db, user, action, target, new_user)
    except users.UserError as e:
        return jsonify(success=False, error=str(e)), 400
    drive.sync()
    result = {"success": True}
    if action == "transfer":
        name = new_user["username"].strip() if new_user else target["username"]
        u = quota.usage(db, db.execute("SELECT id FROM users WHERE username = ?", (name,)).fetchone()[0])
        result.update(receiver=name, over_quota=bool(u["quota"]) and u["used"] > u["quota"])
    log_event("admin_delete_user", admin=current_user.username, user=user["username"], files=action,
              count=count, to=result.get("receiver"), new_user=bool(new_user))
    return jsonify(result)


# ---------------------------------------------------------------- settings

def _whole(value):
    """Empty -> 0, a non-negative integer -> itself, anything else -> None."""
    try:
        n = int(value) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


@bp.route("/api/admin/settings")
@admin_api
def get_settings():
    db = get_db()
    limit = int(get_setting(db, "fetch_limit_bytes", 0))
    minutes = get_setting(db, "fetch_timeout_minutes")
    minutes = int(minutes) if minutes else int(current_app.config["FETCH_TOTAL_TIMEOUT"] // 60)
    return jsonify(fetch_limit_mb=limit // (1024 * 1024) or None, fetch_timeout_minutes=minutes or None,
                   drive_available=drive.available(), drive_default=get_setting(db, "drive_default", "manual"),
                   stream_hours=stream_hours(db))


@bp.route("/api/admin/settings", methods=["PATCH"])
@admin_api
def update_settings():
    data = request.get_json(silent=True) or {}
    db = get_db()
    if "fetch_limit_mb" in data:
        mb = _whole(data["fetch_limit_mb"])
        if mb is None:
            return jsonify(success=False, error="The limit must be a whole number of MB."), 400
        set_setting(db, "fetch_limit_bytes", mb * 1024 * 1024 or None)
    if "fetch_timeout_minutes" in data:
        minutes = _whole(data["fetch_timeout_minutes"])
        if minutes is None:
            return jsonify(success=False, error="The time limit must be a whole number of minutes."), 400
        set_setting(db, "fetch_timeout_minutes", minutes)  # 0 = no time limit
    if "drive_default" in data:
        if data["drive_default"] not in ("all", "manual"):
            return jsonify(success=False, error="Invalid network drive setting."), 400
        set_setting(db, "drive_default", data["drive_default"])
    if "stream_hours" in data:
        hours = _whole(data["stream_hours"])
        if not hours or hours > STREAM_HOURS_MAX:
            return jsonify(success=False, error="The link must last a whole number of hours, from 1 to 720."), 400
        set_setting(db, "stream_hours", hours)
    db.commit()
    if "drive_default" in data:
        drive.sync()
    log_event("admin_update_settings", admin=current_user.username, changes=",".join(sorted(data)))
    return jsonify(success=True)


# ---------------------------------------------------------------- Android app (APK hosting)

def _install_apk(save, force, source, kind="android"):
    """save(tmp_path) writes the new APK (or raises ApkError); it is checked and becomes current.
    A lower versionCode than the current one needs force; the same file again changes nothing."""
    cfg = current_app.config
    os.makedirs(apps.app_dir(cfg), exist_ok=True)
    tmp = os.path.join(apps.app_dir(cfg), f"upload-{secrets.token_hex(8)}.tmp")
    try:
        save(tmp)
        meta = apps.read_apk(tmp)
        db = get_db()
        old = apps.current(db, kind)
        if old and meta["sha256"] == old["sha256"] and os.path.isfile(apps.apk_path(cfg, kind)):
            return jsonify(success=True, unchanged=True, app=apps.public_json(old, kind))
        if old and meta["version_code"] < old["version_code"] and not force:
            return jsonify(success=False, downgrade=True, current=old["version_name"], uploaded=meta["version_name"],
                           error="This APK is older than the current one."), 409
        meta = apps.install(db, cfg, tmp, meta, kind)
        db.commit()
    except apps.ApkError as e:
        return jsonify(success=False, error=str(e)), 400
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    log_event("admin_app_upload", admin=current_user.username, source=source, version=meta["version_name"],
              version_code=meta["version_code"], previous=old["version_name"] if old else None, kind=kind)
    return jsonify(success=True, app=apps.public_json(meta, kind))


@bp.route("/api/admin/app/android", methods=["POST"])
@admin_api
def upload_apk():
    """Multipart: apk=<file>, force=1 to accept a lower versionCode than the current one."""
    upload = request.files.get("apk")
    if upload is None:
        return jsonify(success=False, error="Choose an APK file."), 400
    return _install_apk(upload.save, request.form.get("force") == "1", "upload")


@bp.route("/api/admin/app/android/github", methods=["POST"])
@admin_api
def fetch_apk_from_github():
    """{force: bool}: download the latest GitHub release's APK (checked against its .sha256)."""
    repo = current_app.config["ANDROID_RELEASES_REPO"]
    force = bool((request.get_json(silent=True) or {}).get("force"))
    return _install_apk(lambda tmp: apps.fetch_github(repo, tmp), force, "github")


@bp.route("/api/admin/app/android", methods=["PATCH"])
@admin_api
def update_apk_info():
    """{notes: {fa, en}, min_version_code: "1.0.1" | 10001 | null}"""
    data = request.get_json(silent=True) or {}
    db = get_db()
    meta = apps.current(db)
    if meta is None:
        return jsonify(success=False, error="No Android app has been uploaded yet."), 404
    if "notes" in data:
        notes = data["notes"] if isinstance(data["notes"], dict) else {}
        meta["notes"] = {lang: str(notes.get(lang) or "").strip()[:4000] for lang in ("fa", "en")}
    if "min_version_code" in data:
        value = data["min_version_code"]
        code = apps.version_code(value) if value not in (None, "") else None
        if value not in (None, "") and code is None:
            return jsonify(success=False, error="Enter the minimum version like 1.0.1."), 400
        meta["min_version_code"] = code
    apps.save(db, meta)
    db.commit()
    log_event("admin_app_update", admin=current_user.username, changes=",".join(sorted(data)))
    return jsonify(success=True, app=apps.public_json(meta))


# The admin app's APK: fetched from GitHub so an admin's phone can install it from this server.

@bp.route("/api/admin/app/admin")
@admin_api
def admin_app_info():
    meta = apps.available("admin")
    if meta is None:
        return jsonify(success=False, error="The admin app has not been downloaded yet."), 404
    resp = jsonify(apps.public_json(meta, "admin"))
    resp.cache_control.no_cache = True
    return resp


@bp.route("/api/admin/app/admin.apk")
@admin_api
def admin_app_apk():
    meta = apps.available("admin")
    if meta is None:
        abort(404)
    version = re.sub(r"[^A-Za-z0-9._-]", "", meta["version_name"]) or str(meta["version_code"])
    return send_file(apps.apk_path(current_app.config, "admin"), mimetype=apps.APK_MIME, as_attachment=True,
                     download_name=f"simplecloud-admin-{version}.apk", conditional=True)


@bp.route("/api/admin/app/admin/github", methods=["POST"])
@admin_api
def admin_app_github():
    """{force: bool}: download the latest GitHub release's simplecloud-admin-<version>.apk."""
    repo = current_app.config["ANDROID_RELEASES_REPO"]
    force = bool((request.get_json(silent=True) or {}).get("force"))
    return _install_apk(lambda tmp: apps.fetch_github(repo, tmp, "admin"), force, "github", "admin")


# ---------------------------------------------------------------- activity log

EVENTS_PAGE = 100


@bp.route("/api/admin/events")
@admin_api
def list_events():
    """?user= ?event= ?q=<text in details or IP> ?from=<unix ts> ?to=<unix ts> ?before=<id: next page>"""
    db = get_db()
    where, params = [], []
    args = request.args
    if args.get("user"):
        where.append("username = ?")
        params.append(args["user"])
    if args.get("event"):
        where.append("event = ?")
        params.append(args["event"])
    if args.get("q"):
        like = "%" + args["q"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(details LIKE ? ESCAPE '\\' OR ip LIKE ? ESCAPE '\\' OR username LIKE ? ESCAPE '\\')")
        params += [like, like, like]
    for key, op in (("from", ">="), ("to", "<"), ("before", None)):
        if args.get(key):
            try:
                value = float(args[key])
            except ValueError:
                return jsonify(success=False, error="Invalid filter."), 400
            where.append(f"ts {op} ?" if op else "id < ?")
            params.append(value)
    sql = "SELECT * FROM events" + (" WHERE " + " AND ".join(where) if where else "")
    rows = db.execute(sql + " ORDER BY id DESC LIMIT ?", (*params, EVENTS_PAGE + 1)).fetchall()
    more = len(rows) > EVENTS_PAGE
    rows = rows[:EVENTS_PAGE]
    result = {"events": [{"id": r["id"], "ts": r["ts"], "event": r["event"], "user": r["username"], "ip": r["ip"],
                          "details": json.loads(r["details"]) if r["details"] else {}} for r in rows],
              "next": rows[-1]["id"] if more else None}
    if not args.get("before"):  # filter choices, with the first page only
        result["event_types"] = [r[0] for r in db.execute("SELECT DISTINCT event FROM events ORDER BY event")]
        result["users"] = [r[0] for r in db.execute("SELECT DISTINCT username FROM events WHERE username IS NOT NULL "
                                                    "ORDER BY username COLLATE NOCASE")]
    return jsonify(result)


# ---------------------------------------------------------------- system / storage dashboard

@bp.route("/api/admin/system")
@admin_api
def system_stats():
    cfg = current_app.config
    data = dict(system.storage_stats(get_db(), cfg))
    data["backups"] = system.backup_status(cfg)
    data["backup_run"] = system.latest_run(get_db())
    return jsonify(data)


@bp.route("/api/admin/backup", methods=["GET"])
@admin_api
def backup_run_status():
    return jsonify(run=system.latest_run(get_db()))


@bp.route("/api/admin/backup", methods=["POST"])
@admin_api
def backup_now():
    cfg = current_app.config
    status = system.backup_status(cfg)
    if not status["writable"]:
        return jsonify(success=False, error="The backup folder is not writable by the Simple Cloud service.",
                       folder=status["folder"]), 409
    try:
        run_id = system.start_backup(get_db(), cfg, current_user.username, current_app.logger)
    except system.BackupBusy as busy:
        return jsonify(success=False, error="A backup is already running.", run=busy.args[0]), 409
    log_event("admin_backup_start", admin=current_user.username, run=run_id)
    return jsonify(success=True, run=system.latest_run(get_db())), 202
