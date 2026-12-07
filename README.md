<div align="center">

<img src="static/cloud.png" alt="Simple Cloud logo" width="120">

# Simple Cloud

**A small, self-hosted file cloud for your home or team network.**

Files, sharing, an Android app and an admin panel, with one installer script and no internet needed.

[![License: GPL v3](https://img.shields.io/badge/license-GPLv3-blue.svg)](./LICENSE)
![Python](https://img.shields.io/badge/python-3-3776AB?logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/flask-3-000000?logo=flask&logoColor=white)
![SQLite](https://img.shields.io/badge/sqlite-003B57?logo=sqlite&logoColor=white)
![Languages](https://img.shields.io/badge/UI-فارسی%20%7C%20English-4BA3E3)

[Install](#-install) · [Features](#-features) · [Android app](#-android-app) · [Configuration](#%EF%B8%8F-configuration) · [Development](#-development)

</div>

---

## ✨ Why Simple Cloud

- **Runs on your LAN.** Plain HTTP on a name like `http://cloud.local`. Fonts and scripts are bundled, so nothing loads from the internet.
- **Small and easy to understand.** Flask + SQLite + plain HTML/CSS/JS. There's no build step and no extra database server.
- **Persian first.** The interface is right-to-left Persian by default, and English is one click away.
- **One command to install** on Ubuntu or Debian, and the same command upgrades it.

## 🚀 Features

<table>
<tr>
<td width="50%" valign="top">

### 📁 Files
- Folders, search across all folders, sorting, grid and list views
- Previews for images, video, audio, PDF and text
- **Play in VLC / MX Player:** any video (MKV included) streams to the player of your choice, with seeking
- Thumbnails for images, PDFs, videos and music covers
- Rename, move, and multi-select to download as ZIP or delete
- **Trash:** restore within 30 days (`TRASH_DAYS`)
- **Windows network drive** (optional): map your space as `\\cloud.lan\username`, with its own password

</td>
<td width="50%" valign="top">

### ⬆️ Upload
- Drag and drop many files at once
- Chunked and **resumable**: a dropped connection continues where it stopped
- **Fetch from URL:** the server downloads in the background with a progress bar (private addresses are blocked)

</td>
</tr>
<tr>
<td valign="top">

### 🔗 Sharing
- **Share links** for files and folders, with optional expiry, password, download limit and required sign-in
- Folders download as ZIP, and every link can be revoked
- **Upload links:** let others drop files into one of your folders

</td>
<td valign="top">

### 🛡️ Accounts & security
- Per-user storage quota and optional **two-factor sign-in** (TOTP)
- Users only see their own files
- Captcha, login lockout, CSRF protection, strict CSP
- Uploads are stored under random names

</td>
</tr>
<tr>
<td valign="top">

### 📊 Admin dashboard
- Disk usage, storage per user and the largest files
- Warnings for over-committed quotas, low disk space and old backups
- A searchable activity log
- Users can be managed in the web panel or from the [command line](./User%20management%20cli.md)

</td>
<td valign="top">

### 🎨 Interface
- Mobile-first, with light and dark mode
- Keyboard and screen-reader friendly (WCAG AA contrast)
- Bundled Vazirmatn and Fira Sans fonts

</td>
</tr>
</table>

## 📱 Android app

1. In the web interface, open **Settings → Devices** and scan the QR code with the app.
2. The phone gets its own revocable key. Your password is never stored on it.
3. The admin uploads the APK on the admin page, or fetches the latest GitHub release with one button. Phones install and update it from the server's `/app` page, with no internet needed.

The API is documented in [docs/api.md](./docs/api.md).

## 📦 Install

On a fresh **Ubuntu Server 24.04** (Debian 12 works too):

```bash
git clone https://github.com/Amirabbasjadidi/Simple-Cloud.git
cd Simple-Cloud
sudo ./install.sh --domain cloud.local --backup-timer
```

Then open `http://cloud.local` and sign in as the admin.

**Upgrading** uses the same script:

```bash
cd Simple-Cloud && git pull && sudo ./install.sh
```

📖 The full guide covers the DNS record on a MikroTik router, the first admin password, backups, restore, moving from an old install and every installer option. It's in **[How to install.md](./How%20to%20install.md)**.

## ⚙️ Configuration

Settings are read from `/etc/simplecloud.env`, which the installer creates. Environment variables override them. After a change, run `sudo systemctl restart simplecloud`.

<details>
<summary><b>All settings</b></summary>

| Setting | Default | Meaning |
|---|---|---|
| `SECRET_KEY` | (generated) | Signs sessions. Keep it secret; changing it signs everyone out. |
| `DATABASE`, `UPLOAD_FOLDER`, `BACKUP_FOLDER` | `/var/lib/simplecloud/...` | Data locations. |
| `DB_BACKUP_FOLDER` | `BACKUP_FOLDER` | Where database backups go (installer: `--backup-dir`). |
| `DEFAULT_LANG` | `fa` | Interface language until a user picks one (`fa` or `en`). |
| `MAX_CONTENT_LENGTH` | 2 GiB | Largest single request (Nginx is sized from it). |
| `MAX_FILE_SIZE` | 10 GiB | Largest stored file (chunked uploads and URL fetches). |
| `DEFAULT_QUOTA_BYTES` | 0 | Quota for new users; 0 = unlimited. |
| `MIN_PASSWORD_LENGTH` | 8 | |
| `BACKUP_KEEP` | 14 | Database backups kept (installer: `--backup-keep`). |
| `BACKUP_MAX_AGE_HOURS`, `LOW_DISK_PERCENT` | 26, 10 | Dashboard warnings: newest database backup older than this; less free disk than this. |
| `STATS_CACHE_SECONDS` | 60 | How long the dashboard's storage figures are cached. |
| `TRASH_DAYS` | 30 | Days a deleted file stays in the trash before it is removed for good. |
| `ANDROID_RELEASES_REPO` | `Amirabbasjadidi/Simple-Cloud-Android` | GitHub repository the admin page's "Get the latest from GitHub" button downloads the APK from. |
| `EVENTS_KEEP_DAYS` | 180 | Days the admin activity log keeps an event. |
| `SHARE_GRANT_SECONDS` | 43200 (12 h) | After a share-link download is counted, that browser or download manager may resume, retry and fetch in parallel segments for this long without using up the download limit. |
| `LOGIN_MAX_FAILURES_USER` / `_IP`, `LOGIN_LOCKOUT_SECONDS` | 5 / 20, 900 | Login lockout. |
| `COOKIE_SECURE` | 0 | Keep 0 on plain HTTP. Set 1 only if the site is served over HTTPS. |
| `PROXY_COUNT` | 1 (installer) | Number of reverse proxies in front of the app. |

</details>

## 💾 Backups

- **Nightly database backup** with `--backup-timer`. It can write to another disk or a NAS with `--backup-dir`.
- A **"Back up now"** button on the admin dashboard.
- A **manual full backup** that includes all uploads. See [How to install.md](./How%20to%20install.md).

## 🛠 Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
SECRET_KEY=dev DATABASE=dev-data/database.db UPLOAD_FOLDER=dev-data/uploads flask --app app run
pytest
```

**Translations:** the English strings are the keys, and Persian lives in `simplecloud/translations/fa.json`. A test fails if a string in the templates or scripts has no Persian translation.

<details>
<summary><b>Project layout</b></summary>

| Path | What's there |
|---|---|
| `simplecloud/` | The Flask app: blueprints for files, shares, uploads, admin, devices… |
| `templates/`, `static/` | Pages, styles and scripts (no build step) |
| `tests/` | pytest suite |
| `install.sh`, `deploy/` | Installer, Nginx config |
| `docs/api.md` | API for the Android app |

</details>

## 📄 License

[GNU GPL v3.0](./LICENSE).

Bundled third-party files:
- Vazirmatn and Fira Sans (SIL OFL 1.1, `static/fonts/*/OFL.txt`)
- qrcode-generator (MIT, `static/vendor/qrcode-generator.LICENSE`)

## 💬 Contact

Open a [GitHub issue](https://github.com/Amirabbasjadidi/Simple-Cloud/issues) or visit [amirabbasjadidi.ir](https://amirabbasjadidi.ir/).
