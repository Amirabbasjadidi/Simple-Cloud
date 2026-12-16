"""The Android app's APK, hosted here so phones on the LAN can install and update it without the internet.

The admin uploads the signed APK (from GitHub Releases) on the admin page; it is stored as
<data dir>/app/android.apk (next to the database: the systemd unit only allows writes there) and
its metadata in the settings table. Public, no sign-in: GET /api/app/android (what the in-app
updater checks), GET /app/android.apk and the download page GET /app.

The admin app (kind "admin") has its own slot, <data dir>/app/android-admin.apk, filled from the
latest GitHub release's simplecloud-admin-<version>.apk. Admins only: its info and download are
under /api/admin/app/admin (admin.py).
"""
import hashlib
import json
import os
import re
import struct
import time
import zipfile

import requests
from flask import Blueprint, abort, current_app, jsonify, render_template, send_file, url_for

from .db import get_db, get_setting, set_setting
from .i18n import current_lang

bp = Blueprint("apps", __name__)

# kind -> (settings key, file name in app_dir, GitHub release asset)
KINDS = {"android": ("android_app", "android.apk", re.compile(r"^simplecloud-(?!admin-).+\.apk$")),
         "admin": ("android_admin_app", "android-admin.apk", re.compile(r"^simplecloud-admin-.+\.apk$"))}
APK_MIME = "application/vnd.android.package-archive"
ATTR_VERSION_CODE = 0x0101021b
ATTR_VERSION_NAME = 0x0101021c


class ApkError(ValueError):
    pass


def app_dir(cfg):
    return os.path.join(os.path.dirname(os.path.abspath(cfg["DATABASE"])), "app")


def apk_path(cfg, kind="android"):
    return os.path.join(app_dir(cfg), KINDS[kind][1])


def _string_pool(data, start):
    """Strings of an AXML string pool chunk (UTF-8 or UTF-16)."""
    _type, header_size, _size, count, _styles, flags, strings_start, _ = struct.unpack_from("<HHIIIIII", data, start)
    utf8 = flags & 0x100
    offsets = struct.unpack_from(f"<{count}I", data, start + header_size)
    base = start + strings_start
    out = []
    for off in offsets:
        p = base + off
        if utf8:
            p += 2 if data[p] & 0x80 else 1  # length in UTF-16 units, unused
            n = data[p]
            if n & 0x80:
                n = ((n & 0x7F) << 8) | data[p + 1]
                p += 1
            out.append(data[p + 1:p + 1 + n].decode("utf-8", "replace"))
        else:
            n = struct.unpack_from("<H", data, p)[0]
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", data, p + 2)[0]
                p += 2
            out.append(data[p + 2:p + 2 + 2 * n].decode("utf-16-le", "replace"))
    return out


def version_code(value):
    """The versionCode for "1.0.1" (major*10000 + minor*100 + patch, as the app's release workflow
    numbers them) or for a plain code ("10001", 10001); None if it is neither."""
    text = str(value).strip().lstrip("vV")
    m = re.fullmatch(r"(\d+)\.(\d{1,2})\.(\d{1,2})", text)
    if m:
        major, minor, patch = map(int, m.groups())
        return major * 10000 + minor * 100 + patch
    return int(text) if text.isdigit() and int(text) > 0 else None


def manifest_versions(data):
    """(versionCode, versionName) from a binary AndroidManifest.xml (AXML). Attributes are matched by
    resource id (android:versionCode 0x0101021b, android:versionName 0x0101021c), or by name if the
    file has no resource map."""
    if len(data) < 8 or struct.unpack_from("<H", data, 0)[0] != 0x0003:
        raise ApkError("AndroidManifest.xml is not a binary Android manifest.")
    strings, res_ids = [], []
    pos = struct.unpack_from("<H", data, 2)[0]
    while pos + 8 <= len(data):
        ctype, header_size, size = struct.unpack_from("<HHI", data, pos)
        if size < 8:
            break
        if ctype == 0x0001:
            strings = _string_pool(data, pos)
        elif ctype == 0x0180:
            res_ids = list(struct.unpack_from(f"<{(size - header_size) // 4}I", data, pos + header_size))
        elif ctype == 0x0102:  # start element: the first one is <manifest>
            attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, pos + header_size + 8)
            code = name = None
            for i in range(attr_count):
                a = pos + header_size + attr_start + i * attr_size
                _ns, name_idx, raw, _vsize, _res0, vtype, value = struct.unpack_from("<IIIHBBI", data, a)
                rid = res_ids[name_idx] if name_idx < len(res_ids) else None
                attr = strings[name_idx] if name_idx < len(strings) else ""
                if rid == ATTR_VERSION_CODE or (rid is None and attr == "versionCode"):
                    code = value if 0x10 <= vtype <= 0x11 else None  # TYPE_INT_DEC / TYPE_INT_HEX
                elif rid == ATTR_VERSION_NAME or (rid is None and attr == "versionName"):
                    idx = raw if raw != 0xFFFFFFFF else (value if vtype == 0x03 else None)
                    name = strings[idx] if idx is not None and idx < len(strings) else None
            if code is None:
                raise ApkError("The APK has no versionCode.")
            return code, name or str(code)
        pos += size
    raise ApkError("AndroidManifest.xml has no <manifest> element.")


def read_apk(path):
    """{version_code, version_name, size, sha256} of an APK file, or ApkError."""
    try:
        with zipfile.ZipFile(path) as z:
            manifest = z.read("AndroidManifest.xml")
    except (zipfile.BadZipFile, KeyError, OSError):
        raise ApkError("This is not an Android app (APK) file.")
    try:
        code, name = manifest_versions(manifest)
    except (struct.error, IndexError):
        raise ApkError("AndroidManifest.xml could not be read.")
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(block)
    return {"version_code": code, "version_name": name, "size": os.path.getsize(path), "sha256": sha.hexdigest()}


GITHUB_API = "https://api.github.com"
MAX_APK = 300 * 1024 * 1024


def fetch_github(repo, dest, kind="android"):
    """Download the latest release's simplecloud-<version>.apk (simplecloud-admin-<version>.apk for
    the admin app) of repo (owner/name) to dest and check it against the release's .sha256 file.
    ApkError on any failure."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "SimpleCloud"}
    try:
        r = requests.get(f"{GITHUB_API}/repos/{repo}/releases/latest", headers=headers, timeout=20)
        if r.status_code == 404:
            raise ApkError("No release was found on GitHub.")
        r.raise_for_status()
        assets = {a["name"]: a["browser_download_url"] for a in r.json().get("assets", [])}
        prefix = f"https://github.com/{repo}/releases/download/"  # only this repository's own files
        apk = next((n for n in assets if KINDS[kind][2].match(n) and assets[n].startswith(prefix)), None)
        if apk is None:
            raise ApkError("The latest GitHub release has no APK file.")
        if not assets.get(apk + ".sha256", "").startswith(prefix):
            raise ApkError("The GitHub release has no SHA-256 file for the APK.")
        sums = requests.get(assets[apk + ".sha256"], headers=headers, timeout=20)
        sums.raise_for_status()
        expected = (sums.text.split() or [""])[0].lower()
        sha = hashlib.sha256()
        size = 0
        with requests.get(assets[apk], headers=headers, timeout=(20, 60), stream=True) as dl, open(dest, "wb") as f:
            dl.raise_for_status()
            for block in dl.iter_content(1024 * 1024):
                size += len(block)
                if size > MAX_APK:
                    raise ApkError("The APK on GitHub is too large.")
                sha.update(block)
                f.write(block)
    except ApkError:  # a ValueError too: keep its own message
        raise
    except requests.RequestException:
        raise ApkError("Could not download from GitHub. Check the server's internet connection, or upload the APK by hand.")
    except (ValueError, KeyError, TypeError, AttributeError):  # unexpected API answer
        raise ApkError("GitHub returned an unexpected answer.")
    if sha.hexdigest() != expected:
        raise ApkError("The downloaded APK does not match its SHA-256 checksum.")


def current(db, kind="android"):
    raw = get_setting(db, KINDS[kind][0])
    return json.loads(raw) if raw else None


def save(db, meta, kind="android"):
    set_setting(db, KINDS[kind][0], json.dumps(meta))


def install(db, cfg, tmp, meta, kind="android"):
    """Make the checked upload at tmp the current APK; keeps notes and the minimum version."""
    os.replace(tmp, apk_path(cfg, kind))
    old = current(db, kind) or {}
    meta = dict(meta, uploaded_at=time.time(), notes=old.get("notes") or {"fa": "", "en": ""},
                min_version_code=old.get("min_version_code"))
    save(db, meta, kind)
    return meta


def public_json(meta, kind="android"):
    return {"version_name": meta["version_name"], "version_code": meta["version_code"], "size": meta["size"],
            "sha256": meta["sha256"],
            "download_url": url_for("apps.android_apk" if kind == "android" else "admin.admin_app_apk"),
            "notes": meta["notes"], "min_version_code": meta["min_version_code"], "uploaded_at": meta["uploaded_at"]}


def available(kind="android"):
    meta = current(get_db(), kind)
    return meta if meta and os.path.isfile(apk_path(current_app.config, kind)) else None


@bp.route("/api/app/android")
def android_info():
    meta = available()
    if meta is None:
        return jsonify(success=False, error="No Android app has been uploaded yet."), 404
    resp = jsonify(public_json(meta))
    resp.cache_control.no_cache = True
    return resp


@bp.route("/app/android.apk")
def android_apk():
    meta = available()
    if meta is None:
        abort(404)
    version = re.sub(r"[^A-Za-z0-9._-]", "", meta["version_name"]) or str(meta["version_code"])
    return send_file(apk_path(current_app.config), mimetype=APK_MIME, as_attachment=True,
                     download_name=f"simplecloud-{version}.apk", conditional=True)


@bp.route("/app")
def download_page():
    meta = available()
    notes = ""
    if meta:
        notes = meta["notes"].get(current_lang()) or meta["notes"].get("en") or meta["notes"].get("fa") or ""
    return render_template("app_download.html", app=meta, notes=notes,
                           apk_url=url_for("apps.android_apk", _external=True))
