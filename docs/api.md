# Simple Cloud API for apps

This is the HTTP API the Android app (and any other client) uses. The web interface calls the same
endpoints with a session cookie; apps use a **device token** instead. Everything here is JSON over
plain HTTP on the local network (for example `http://cloud.lan`): the server is not expected to have
HTTPS.

API version: **1** (`GET /api/version`). Breaking changes will raise this number.

## Conventions

- **Base URL:** whatever the user's server is, e.g. `http://cloud.lan`. It comes from the pairing QR
  code (see below). No path prefix.
- **Auth header** on every request after pairing: `Authorization: Bearer <token>`.
- **Errors:** a non-2xx status with `{"success": false, "error": "<English message>"}`. Show the
  message translated: `GET /api/i18n/fa` returns the server's own catalog `{"English": "فارسی"}`;
  unknown messages are shown as they are. Some errors carry extra fields (listed per endpoint).
- **Status codes that matter:** `400` bad input, `401` not signed in / token revoked,
  `403` not allowed, `404` not found (also for other users' items), `409` conflict, `410` gone
  (expired link, limit reached), `413` too large, `429` rate limited, `507` over storage quota.
- **IDs** are integers (files, folders, shares, devices), except upload ids and fetch-job ids
  (random strings).
- **Timestamps:** `created_at` of files and folders is UTC text `"YYYY-MM-DD HH:MM:SS"`. Everything
  else (`deleted_at`, `expires_at`, `last_seen`, ...) is Unix seconds (float).
- **Names** are Unicode (Persian is normal). Downloads send the name as
  `Content-Disposition: attachment; filename*=UTF-8''<percent-encoded>` (RFC 5987).
- **Folders:** `folder_id` / `parent_id` = `null` means the root ("My files").
- **Android:** cleartext HTTP must be allowed for the user's server (network security config).

## 1. Pairing (getting a token)

The user opens **Settings → Devices → Add device** on the website. It shows a QR code and the same
data as text, valid for **10 minutes**, usable **once**:

```
simplecloud://pair?server=http%3A%2F%2Fcloud.lan&code=ABCDEFGHJK
```

The QR image uses whole pixels per module with the standard 4-module white quiet zone.
Manual entry fallback: server address + code shown as `ABCDE-FGHJK`. Codes use only
`ABCDEFGHJKMNPQRSTUVWXYZ23456789`; normalize by upper-casing and dropping everything else
(dashes, spaces) — the server does the same.

### `GET /api/version` (no auth)
Check an address is a Simple Cloud server before pairing.
```json
{"name": "Simple Cloud", "api": 1}
```

### `POST /api/devices/pair` (no auth, no CSRF; rate limit 10/min per IP)
```json
{"code": "ABCDE-FGHJK", "name": "Pixel 8", "platform": "android", "app_version": "0.1.0"}
```
`200`:
```json
{"success": true, "token": "…", "api": 1,
 "device": {"id": 7, "name": "Pixel 8"},
 "user": {"username": "amir", "is_admin": false}}
```
`400` `"This pairing code is invalid or has expired."`

Store the token securely (e.g. encrypted with an Android Keystore key). It never expires on its own;
the user can sign the device out on the website. Then every request gets
`401 {"success": false, "error": "This device was signed out. Pair it again.", "device_revoked": true}`
— clear the token and show the pairing screen.

If an admin **disables the account**, requests get
`403 {"success": false, "error": "This account is disabled. Contact the administrator.", "account_disabled": true}`.
Keep the token: the device is still paired and works again once the account is re-enabled.

### `DELETE /api/devices/me`
The app's own "disconnect": the device signs itself out with its token, so the server forgets it too
(not just the phone). `{"success": true}`; afterwards the token gets `401 device_revoked`. Clear the
token locally even if this request fails (e.g. offline) — the user can still remove the device on the
website. A browser session gets `400`.

A token reaches the file APIs only. Admin pages, password/2FA changes and device management answer
`403 "Not available to apps."` (The admin app's token is different: see section 9.)

### `GET /api/me`
```json
{"username": "amir", "is_admin": false, "api": 1,
 "usage": {"used": 123456, "reserved": 0, "quota": 21474836480},
 "device": {"id": 7, "name": "Pixel 8"}}
```
`quota` `null` = unlimited. `reserved` = unfinished uploads. Files in the trash count in `used`.

### `GET /api/i18n/<lang>` (no auth)
`fa` → translation catalog object; `en` → `{}`.

## 2. Browsing

### `GET /api/files`
Query: `folder=<id>|root` (default root), or `q=<text>` to search all folders by name;
`sort=date|name|size` (default `date`), `order=asc|desc` (default `desc` for date, else `asc`). Folders come first; with `sort=size` they are ordered by everything inside them (sub-folders included), otherwise by name (date: by creation).
```json
{"folder": {"id": 3, "name": "Photos", "parent_id": null, "created_at": "2026-11-20 10:00:00"},
 "breadcrumbs": [{"id": 3, "name": "Photos"}],
 "search": false,
 "folders": [{"id": 4, "name": "2026", "parent_id": 3, "created_at": "…"}],
 "files": [{
   "id": 18, "name": "IMG_0001.jpg", "size": 2345678, "mime_type": "image/jpeg",
   "created_at": "2026-11-28 09:12:00", "folder_id": 3,
   "preview_kind": "image",
   "download_url": "/files/18/download", "preview_url": "/files/18/preview",
   "thumb": null, "thumb_url": "/files/18/thumb",
   "uploaded_by": null, "via_link": false, "streamable": false}]}
```
- `folder` is `null` at the root; unknown folder → `404`.
- `preview_kind`: `image | video | audio | pdf | text | null` (null = download only).
- `thumb`: for image/pdf/audio and **every video (MKV, AVI, MOV… too, even when `preview_kind` is
  null)** — `ready` (GET `thumb_url`, a JPEG about 320 px on the short side), `none` (nothing to show;
  **for an image: use `preview_url` itself**, it is small: ≤ 100 KB or ≤ 320 px), `missing` (not made
  yet: for **video and audio just GET `thumb_url`** — the server grabs a frame with ffmpeg / reads the
  cover on that first request, which can take a few seconds; `404` = none. For an image or PDF the
  client draws it and PUTs it; an image: use `preview_url` meanwhile, downscaled); `null` for other kinds.
- `uploaded_by` / `via_link`: the file came through an upload link (and who, if they were signed in).
- `streamable`: video or audio (by type or extension, MKV included) — offer "Play in another app", see §3.

### `GET /api/folders`
Every folder of the user, flat: `{"folders": [folder, …]}`. Build paths from `parent_id`.

### `GET /api/usage`
`{"used": …, "reserved": …, "quota": …}` (same as in `/api/me`).

## 3. Files and folders

| Action | Request | Notes |
|---|---|---|
| Download | `GET /files/<id>/download` | Supports `Range` (resume) and `If-None-Match`. |
| Inline view | `GET /files/<id>/preview` | Same bytes with the real type for image/video/audio/pdf; text as `text/plain`. `?raw=1` on a PDF returns it as `text/plain` without a filename (for in-app PDF renderers). |
| Thumbnail | `GET /files/<id>/thumb` | Image bytes, or `404`. |
| Upload thumbnail | `PUT /files/<id>/thumb` | image/pdf (video still accepted, not needed: the server makes video thumbnails); body = JPEG ≤ 300 KB, `Content-Type: image/jpeg`; empty body = "none" (for an image: it is its own thumbnail). Optional: the web makes these itself; an app may too (≈320 px on the short side, at most 1280 px long). |
| Rename / move | `PATCH /api/files/<id>` `{"name": "…", "folder_id": 3}` | Either field. `409` if the name exists there. Returns `{"success": true, "file": {…}}`. |
| To trash | `DELETE /api/files/<id>` | Moves to the trash (restorable for 30 days). |
| Several to trash | `POST /api/items/delete` `{"files": [1,2], "folders": [3]}` | Folders are removed; their files go to the trash. `{"deleted_files": n}`. |
| ZIP | `GET /files/zip?files=1,2&folders=3` | Streamed ZIP, no `Range`/resume, no `Content-Length`. |
| Stream link | `POST /api/files/<id>/stream` | Video/audio only (`streamable`), else `400`. Returns `{"success": true, "url": "http://cloud.lan/stream/<token>/<name>", "expires_at": 1796..., "valid_hours": 12}`. See below. |
| New folder | `POST /api/folders` `{"name": "Camera", "parent_id": null}` | `409` if it exists. Returns `{"folder": {…}}`. |
| Rename / move folder | `PATCH /api/folders/<id>` `{"name": "…", "parent_id": 2}` | |
| Delete folder | `DELETE /api/folders/<id>` | Its files go to the trash. |

### Playing in another app (VLC, MX Player…)

`url` from `POST /api/files/<id>/stream` plays **without any sign-in** (no token, no cookie), so it can
be handed to another app: on Android an `ACTION_VIEW` intent with the URL and type `video/*` (or
`audio/*`), which shows the user's players (VLC, MX Player…); those handle every container, audio
track and subtitle themselves. It supports `Range` (seeking) and `HEAD`, ends with the file name
(players show it as the title), and works for `valid_hours` (the admin sets it on the admin page,
1–720, default 12; `expires_at` is the same moment as a Unix time). Shortening the setting also cuts
links already handed out. It stops early (`404`) when the file is
deleted, the user's password changes, or the account is disabled. Ask for a fresh one each time
the user taps play; don't store it.

## 4. Uploading (chunked, resumable)

Use this for every upload; it survives dropped connections and app restarts.

1. **Start:** `POST /api/uploads` `{"name": "IMG_0001.jpg", "size": 2345678, "folder_id": 3}`
   → `{"success": true, "upload_id": "…", "chunk_size": 8388608, "received": 0}`.
   The full size is reserved against the quota now: `507` if it doesn't fit; `413` above the
   server's file size limit. A 0-byte file completes immediately (`file` in this response).
2. **Send chunks in order:** `PUT /api/uploads/<upload_id>?offset=<bytes already sent>` with the
   raw bytes as the body (`Content-Type: application/octet-stream`, `Content-Length` required, at
   most `2 × chunk_size`) → `{"success": true, "received": N}`. The last chunk also returns
   `"file": {…}` (same shape as in `/api/files`; `name` may get ` (1)` if taken).
3. **Wrong offset:** `409 {"error": "Unexpected offset.", "received": N}` → continue from `N`.
4. **Resume later:** `GET /api/uploads/<upload_id>` → `{"received": N, "size": …, "name": …}`;
   continue from `N`. `404` = the upload is gone (abandoned after 24 h idle, or cancelled):
   start over.
5. **Cancel:** `DELETE /api/uploads/<upload_id>`.

**Finished uploads are remembered for 7 days** (`FINISHED_UPLOAD_SECONDS`). If the reply to the last
chunk was lost, both `GET /api/uploads/<upload_id>` and a repeated `PUT` (any offset; nothing is
written) answer:
```json
{"success": true, "received": 2345678, "size": 2345678, "name": "IMG_0001.jpg", "file": {…}}
```
— the same file as the lost reply, so the client marks it done instead of uploading a duplicate.
`"file": null` means it was uploaded but has since been deleted (treat as done). Rare race: if
`received == size` arrives without a `file` key, the server is still finishing; ask again shortly.

Keep `upload_id` + local file identity persisted until the `file` arrives. Retrying a chunk after a
network error is safe: the offset check makes it idempotent.

There is no duplicate detection by content: an auto-backup client must remember what it already
uploaded (e.g. by MediaStore id + size + modified time) — the finished-upload answer above covers
the lost-reply case.

## 5. Trash

| Action | Request |
|---|---|
| List | `GET /api/trash` → `{"files": [{"id", "name", "size", "mime_type", "deleted_at", "purge_at", "folder"}], "total_size", "days"}` (`folder` = original path text; `days` = how long files stay in the trash, `TRASH_DAYS`) |
| Restore | `POST /api/trash/<id>/restore` → `{"folder_id", "name"}` (root if the folder is gone; renamed on clash) |
| Delete for good | `DELETE /api/trash/<id>` |
| Empty | `DELETE /api/trash` → `{"deleted": n}` |

## 6. Share links and upload links

**Share a file / folder:** `POST /api/files/<id>/shares` or `POST /api/folders/<id>/shares`
```json
{"expires_hours": 24, "password": "", "max_downloads": 3, "login_required": false}
```
All optional (`null`/empty = none). Returns `{"share": {…}}`:
```json
{"id": 5, "kind": "file", "file_id": 18, "folder_id": null, "file_name": "IMG_0001.jpg",
 "url": "http://cloud.lan/s/<token>", "created_at": …, "expires_at": …, "has_password": false,
 "max_downloads": 3, "download_count": 0, "login_required": false, "expired": false}
```
List: `GET /api/shares` (optionally `?file_id=` or `?folder_id=`) → `{"shares": [...]}`.
Revoke: `DELETE /api/shares/<id>`.

**Upload link** (others upload into a folder): `POST /api/upload-links`
```json
{"folder_id": 3, "expires_hours": 168, "password": "", "login_required": false, "max_files": 20}
```
→ `{"link": {"id", "url", "folder_id", "folder", "created_at", "expires_at", "has_password",
"login_required", "max_files", "file_count", "expired"}}`.
List: `GET /api/upload-links` (optionally `?folder_id=<id>|root`). Revoke: `DELETE /api/upload-links/<id>`.

## 7. Fetch from URL (server downloads a file)

`POST /api/fetch` `{"url": "https://…", "folder_id": 3}` (or `"urls": [...]`) → `{"jobs": [job]}`;
`GET /api/fetch` → `{"jobs": [...]}`; `GET /api/fetch/<id>` → `{"job": …}`;
`DELETE /api/fetch/<id>` cancels (or dismisses a finished one).
`job`: `{"id", "url", "status": "queued|running|done|failed|cancelled", "done_bytes", "total_bytes",
"file_id", "name", "error", "folder_id", "created_at"}`.

Share links of **Mega** (`mega.nz/file/…#key`, decrypted on the server), **Google Drive**
(`drive.google.com/file/d/<id>/…`, large files too), **MediaFire** (`mediafire.com/file/…`),
**Dropbox** (`dropbox.com/scl/fi/…`) and **Picofile** (`picofile.com/f/<id>/…`) are turned into the file itself. **Folder links** of Mega
(`/folder/…#key`, also a sub-folder `#key/folder/<id>`), MediaFire (`/folder/<key>`) and Dropbox
(`/scl/fo/…`) are saved as **one ZIP** named after the folder (files stored, not compressed; the size
and time limits count for the whole folder; one failing file fails the job). Google Drive folders fail
with an `error`. The name comes from the host (Mega, folders) or the download. The `#key` of a Mega link is
not written to the server log.

## 8. App updates (no auth)

The admin uploads the signed APK on the admin page, or presses "Get the latest from GitHub" (the
server downloads the latest release's `simplecloud-<version>.apk` and checks it against
`simplecloud-<version>.apk.sha256`). Phones install and update it from the server, without the internet. These endpoints need no sign-in and also work with a device token.

### `GET /api/app/android`
```json
{"version_name": "1.2.3", "version_code": 10203, "size": 27706509,
 "sha256": "5da8…0c53", "download_url": "/app/android.apk",
 "notes": {"fa": "…", "en": "…"}, "min_version_code": 10000, "uploaded_at": 1795000000.0}
```
`404` when no APK has been uploaded. `notes` values may be empty strings. `min_version_code` (the
admin enters it as a version such as `1.0.1`; stored as major*10000 + minor*100 + patch)
`null` = no minimum; an app whose versionCode is lower should require the update before use.
`version_code` can go down if the admin deliberately replaced the APK with an older one: offer an
update only when it is higher than the installed one. Sent with `Cache-Control: no-cache`.

### `GET /app/android.apk`
The APK (`application/vnd.android.package-archive`, attachment `simplecloud-<version_name>.apk`).
Supports `Range` (resume) and `If-None-Match`. Check the downloaded file's SHA-256 against `sha256`.

### `GET /app`
A public HTML download page (version, notes in the page language, a download button, a QR code of
the APK's absolute URL, install steps). Settings → Devices → Add device links to it.

## 9. Admin app (a separate app, admins only)

A second Android app, only for managing the server from a phone: its own package, signature, name and
icon, built from the same repository (a product flavor). It does **not** show files. It pairs like the
normal app, but with its own kind of code and token.

### Pairing
On the website an admin opens **Settings → Devices → Add admin app**, types the password again (and
the current 2FA code, if 2FA is on), and gets a QR code with its own scheme:
```
simplecloud-admin://pair?server=http%3A%2F%2Fcloud.lan&code=ABCDEFGHJK
```
Same rules as section 1 (10 minutes, once, `ABCDE-FGHJK`). The admin app redeems it with
`POST /api/devices/pair` and **`"admin": true`**:
```json
{"code": "ABCDE-FGHJK", "name": "Pixel 8", "platform": "android", "app_version": "1.0.0", "admin": true}
```
`200` as in section 1, with `"device": {"id": 9, "name": "Pixel 8", "admin": true}`.

Each kind of code works only in its own app; a code given to the wrong app is **not** used up:
- an admin code without `"admin": true` (the normal app) → `400 {"wrong_app": true, "error": "This code is for the admin app."}`
- a normal code with `"admin": true` → `400 {"wrong_app": true, "error": "This code is for the Simple Cloud app, not the admin app."}`

### What the admin token reaches
Every `/api/admin/...` endpoint below, plus `GET /api/version`, `GET /api/me` (its `device.admin` is
`true`), `GET /api/i18n/<lang>` and `DELETE /api/devices/me`. Nothing else: the file APIs, the admin
HTML page and device management answer `403 "Not available to apps."`.

If the account stops being an admin, every request gets
`403 {"success": false, "error": "This account is no longer an admin.", "not_admin": true}`: show
that and offer to disconnect. Disabled accounts and signed-out devices answer as in section 1.

### Admin endpoints (the same ones the web admin page uses)
- `GET /api/admin/users` → `{"users": [{"id", "username", "is_admin", "disabled", "quota_bytes" (null = unlimited),
  "used_bytes", "file_count", "totp_enabled", "must_change_password", "is_self", "fetch_unlimited",
  "drive_enabled", "drive_password_set"}]}`
- `POST /api/admin/users` `{"username", "password", "is_admin", "quota_mb" (empty/0 = unlimited), "must_change_password" (default true)}` → `{"success": true, "id"}`
- `PATCH /api/admin/users/<id>` any of `{"disabled", "is_admin", "quota_mb", "fetch_unlimited", "drive_enabled",
  "reset_2fa": true, "reset_password": true}` → `{"success": true}`, plus `"temporary_password"` after
  `reset_password` (show it once). `400` with an `error` for refused changes (own account, last admin).
- `DELETE /api/admin/users/<id>` `{"files": "delete" | "transfer", "to": "<username>"}` or
  `{"files": "transfer", "new_user": {"username", "password", "must_change_password"}}` →
  `{"success": true}` (+ `"receiver"`, `"over_quota"` after a transfer).
- `GET /api/admin/settings` → `{"fetch_limit_mb", "fetch_timeout_minutes", "drive_available", "drive_default": "all" | "manual", "stream_hours"}`;
  `PATCH` the same fields (`null`/`0` = no limit; `stream_hours` 1–720).
- `GET /api/admin/events?user=&event=&q=&from=&to=&before=` → `{"events": [{"id", "ts", "event", "user", "ip", "details"}],
  "next": <id for ?before=, or null>}`; the first page also has `"event_types"` and `"users"` for filters.
  Readable names of the events: `LABELS` in `static/activity.js` (English; translate them with `/api/i18n/fa`).
- `GET /api/admin/system` → disk, quota allocation, storage by user, largest files, `backups`, `backup_run`.
- `GET /api/admin/backup` → `{"run"}`; `POST /api/admin/backup` → `202 {"success": true, "run"}`, `409` if one is running or the folder isn't writable.
- The normal app's APK: `POST /api/admin/app/android` (multipart `apk`, `force=1`), `POST /api/admin/app/android/github` `{"force"}`,
  `PATCH /api/admin/app/android` `{"notes": {"fa", "en"}, "min_version_code": "1.0.1" | null}`. `409 {"downgrade": true, "current", "uploaded"}`
  for an older version: ask, then send again with force.

The exact behaviour is in `simplecloud/admin.py`; the tests in `tests/test_admin.py`, `tests/test_system.py`,
`tests/test_apps.py` and `tests/test_admin_app.py` show every case.

### The admin app's own APK and updates
Publish it in the **same GitHub release** as the normal app, as `simplecloud-admin-<version>.apk` with
`simplecloud-admin-<version>.apk.sha256` (the normal app stays `simplecloud-<version>.apk`; the server
never mixes them up). The admin page's "Get the latest from GitHub" in the Admin app card copies it to
the server, so the phone can install and update it without GitHub:
- `GET /api/admin/app/admin` → `{"version_name", "version_code", "size", "sha256", "download_url": "/api/admin/app/admin.apk", "uploaded_at", ...}`,
  `404` before the first download. `Cache-Control: no-cache`.
- `GET /api/admin/app/admin.apk` → the APK (attachment `simplecloud-admin-<version>.apk`, `Range` supported).
  Admins only (session or admin token); check its SHA-256.
- `POST /api/admin/app/admin/github` `{"force"}` → fetch the latest release's admin APK (same answers as the normal app's).

## Server-side notes for app developers

- Tests showing every flow: `tests/test_devices.py` (pairing, token scope), `tests/test_uploads.py`,
  `tests/test_trash.py`, `tests/test_shares.py`, `tests/test_upload_links.py`.
- Every action an app takes is in the admin activity log under the user's name, like the web.
- Files can also change through the optional Windows network drive (Samba), not only through the
  web and apps: refresh lists as usual; a file saved there keeps its id when overwritten in place.
  The drive's own endpoints (`/api/drive`, `/api/drive/password`) are web-only and refuse device tokens.
