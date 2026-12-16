"""Database + storage migrations, run with `flask migrate [--dry-run]`.

Every step is idempotent and resumable: planned work is persisted in the database before any file
is touched, each file move is committed individually, and a crash at any point can be re-run.
"""
import datetime
import os
import shutil
import sqlite3

from .db import LATEST_VERSION, V3_TABLES, V4_TABLES, V5_STEPS, V6_STEPS, V7_STEPS, V8_STEPS, V9_STEPS, V10_STEPS, connect, ensure_admin, schema_version, table_exists
from .storage import abs_path, guess_mime, new_stored_name


class MigrationError(Exception):
    pass


def columns(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


# ---------------------------------------------------------------- backup

def backup(cfg, echo):
    """Timestamped backup of the DB (SQLite online backup) and uploads/.

    Upload files are hard-linked when possible: the migration only renames files, never rewrites
    them, so a hard link keeps the original bytes at zero extra disk cost. Falls back to copying,
    after checking there is enough free space.
    """
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(cfg["BACKUP_FOLDER"], stamp)
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(cfg["BACKUP_FOLDER"], f"{stamp}-{n}")
        n += 1
    os.makedirs(dest)

    src = sqlite3.connect(cfg["DATABASE"])
    dst = sqlite3.connect(os.path.join(dest, "database.db"))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    upload_root = cfg["UPLOAD_FOLDER"]
    files = []
    for dirpath, _dirs, names in os.walk(upload_root):
        files += [os.path.join(dirpath, n) for n in names]
    copying = False
    for i, path in enumerate(files):
        target = os.path.join(dest, "uploads", os.path.relpath(path, upload_root))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if not copying:
            try:
                os.link(path, target)
                continue
            except OSError:
                copying = True
                need = sum(os.path.getsize(p) for p in files[i:])
                free = shutil.disk_usage(dest).free
                if need * 1.05 > free:
                    raise MigrationError(
                        f"Not enough disk space to back up uploads ({need} bytes needed, {free} free). "
                        f"Free some space or back up {upload_root} manually, then re-run.")
        shutil.copy2(path, target)
    echo(f"Backup written to {dest} ({len(files)} files, {'copied' if copying else 'hard-linked'})")
    return dest


# ---------------------------------------------------------------- v2: user_id FK + UUID storage

FILES_V2 = """CREATE TABLE IF NOT EXISTS files_v2 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    stored_name TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    mime_type TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""

MOVES = """CREATE TABLE IF NOT EXISTS migration_moves (
    legacy_id INTEGER PRIMARY KEY,
    user_id INTEGER,
    name TEXT NOT NULL,
    src TEXT NOT NULL,
    stored_name TEXT,
    status TEXT NOT NULL  -- pending | done | orphan | missing
)"""

AUX_TABLES = [
    "CREATE TABLE IF NOT EXISTS captchas (token TEXT PRIMARY KEY, answer INTEGER NOT NULL, expires_at REAL NOT NULL)",
    """CREATE TABLE IF NOT EXISTS login_failures (id INTEGER PRIMARY KEY AUTOINCREMENT, ip TEXT NOT NULL,
       username TEXT, ts REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_login_failures_ip ON login_failures(ip, ts)",
    "CREATE INDEX IF NOT EXISTS idx_login_failures_user ON login_failures(username, ts)",
]


def _plan_v2(conn, cfg):
    users = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users")}
    plan = []
    for row in conn.execute("SELECT id, name, path, uploaded_by FROM files ORDER BY id"):
        src = os.path.join(cfg["UPLOAD_FOLDER"], os.path.basename(row["path"] or row["name"]))
        uid = users.get(row["uploaded_by"])
        if uid is None:
            status = "orphan"
        elif not os.path.isfile(src):
            status = "missing"
        else:
            status = "pending"
        plan.append({"legacy_id": row["id"], "user_id": uid, "name": row["name"], "src": src,
                     "stored_name": new_stored_name(uid) if status == "pending" else None,
                     "status": status, "owner": row["uploaded_by"]})
    return plan


def migrate_v2(conn, cfg, dry_run, echo):
    legacy = table_exists(conn, "files") and "uploaded_by" in columns(conn, "files")
    if not legacy:
        raise MigrationError("Unexpected schema: no legacy 'files' table with 'uploaded_by'.")

    if table_exists(conn, "migration_moves"):
        plan = [dict(r) for r in conn.execute("SELECT * FROM migration_moves ORDER BY legacy_id")]
        echo("Resuming an interrupted migration.")
    else:
        plan = _plan_v2(conn, cfg)

    if dry_run:
        echo("DB changes:")
        echo("  - add users.must_change_password, tables captchas/login_failures (if missing)")
        echo("  - new files table: user_id FK, stored_name, size, mime_type, created_at")
        echo("  - old files table kept as legacy_files (nothing is dropped)")
        echo("File moves:")
        for p in plan:
            if p["status"] in ("pending", "done"):
                echo(f"  [{p['status']}] #{p['legacy_id']} {p['src']} -> "
                     f"{abs_path(p['stored_name'], cfg['UPLOAD_FOLDER'])}  (name: {p['name']})")
            else:
                why = "owner no longer exists" if p["status"] == "orphan" else "file not found on disk"
                echo(f"  [skip: {why}] #{p['legacy_id']} {p['src']} - left untouched, kept in legacy_files")
        referenced = {os.path.normcase(os.path.abspath(p["src"])) for p in plan}
        for name in sorted(os.listdir(cfg["UPLOAD_FOLDER"])) if os.path.isdir(cfg["UPLOAD_FOLDER"]) else []:
            path = os.path.join(cfg["UPLOAD_FOLDER"], name)
            if os.path.isfile(path) and os.path.normcase(os.path.abspath(path)) not in referenced:
                echo(f"  [stray: not in DB, left untouched] {path}")
        return

    # 1) persist the plan (one transaction) before touching any file
    conn.execute("BEGIN IMMEDIATE")
    cols = columns(conn, "users")
    if "must_change_password" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
    for stmt in AUX_TABLES:
        conn.execute(stmt)
    conn.execute(FILES_V2)
    if not table_exists(conn, "migration_moves"):
        conn.execute(MOVES)
        conn.executemany(
            "INSERT INTO migration_moves (legacy_id, user_id, name, src, stored_name, status) "
            "VALUES (:legacy_id, :user_id, :name, :src, :stored_name, :status)", plan)
    conn.execute("COMMIT")

    # 2) move files one by one; each move + its row commit together, so re-running is safe
    moved = 0
    for p in conn.execute("SELECT * FROM migration_moves WHERE status = 'pending'").fetchall():
        dst = abs_path(p["stored_name"], cfg["UPLOAD_FOLDER"])
        if os.path.isfile(p["src"]) and not os.path.exists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(p["src"], dst)
        elif not os.path.isfile(dst):  # neither place: vanished since planning
            conn.execute("UPDATE migration_moves SET status = 'missing' WHERE legacy_id = ?", (p["legacy_id"],))
            conn.commit()
            continue
        stat = os.stat(dst)
        created = datetime.datetime.fromtimestamp(stat.st_mtime, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR IGNORE INTO files_v2 (id, user_id, name, stored_name, size, mime_type, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (p["legacy_id"], p["user_id"], p["name"], p["stored_name"], stat.st_size, guess_mime(p["name"]), created))
        conn.execute("UPDATE migration_moves SET status = 'done' WHERE legacy_id = ?", (p["legacy_id"],))
        conn.execute("COMMIT")
        moved += 1

    # 3) swap tables
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("ALTER TABLE files RENAME TO legacy_files")
    conn.execute("ALTER TABLE files_v2 RENAME TO files")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_user ON files(user_id)")
    skipped = conn.execute("SELECT legacy_id, src, status FROM migration_moves WHERE status != 'done'").fetchall()
    conn.execute("DROP TABLE migration_moves")
    conn.execute("PRAGMA user_version = 2")
    conn.execute("COMMIT")
    echo(f"v2: moved {moved} file(s) to UUID storage.")
    for s in skipped:
        echo(f"  skipped #{s['legacy_id']} ({s['status']}): {s['src']} - left untouched, row kept in legacy_files")


# ---------------------------------------------------------------- v3: Phase 4 features (pure SQL, atomic)

def migrate_v3(conn, cfg, dry_run, echo):
    if dry_run:
        echo("v3 DB changes:")
        echo("  - users: is_admin, disabled, session_version, quota_bytes, TOTP columns")
        echo("  - users named 'admin' or 'root' become admins; if none, the oldest user does")
        echo("  - files.folder_id; new tables folders, uploads, jobs, shares")
        echo("  - existing logins are signed out once (sessions now carry a version)")
        return
    conn.execute("BEGIN IMMEDIATE")
    for coldef in ("is_admin INTEGER NOT NULL DEFAULT 0", "disabled INTEGER NOT NULL DEFAULT 0",
                   "session_version INTEGER NOT NULL DEFAULT 0", "quota_bytes INTEGER",
                   "totp_secret TEXT", "totp_pending_secret TEXT", "totp_last_step INTEGER NOT NULL DEFAULT 0"):
        conn.execute(f"ALTER TABLE users ADD COLUMN {coldef}")
    conn.execute("""CREATE TABLE folders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id),
        parent_id INTEGER REFERENCES folders(id),
        name TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("CREATE INDEX idx_folders_parent ON folders(user_id, parent_id)")
    conn.execute("ALTER TABLE files ADD COLUMN folder_id INTEGER REFERENCES folders(id)")
    conn.execute("CREATE INDEX idx_files_folder ON files(user_id, folder_id)")
    for stmt in V3_TABLES:
        conn.execute(stmt)
    conn.execute("UPDATE users SET is_admin = 1 WHERE username IN ('admin', 'root')")
    conn.execute("UPDATE users SET is_admin = 1 WHERE id = (SELECT MIN(id) FROM users) "
                 "AND NOT EXISTS (SELECT 1 FROM users WHERE is_admin = 1)")
    admins = [r[0] for r in conn.execute("SELECT username FROM users WHERE is_admin = 1")]
    conn.execute("PRAGMA user_version = 3")
    conn.execute("COMMIT")
    echo(f"v3: admin role given to: {', '.join(admins) or '(no users)'}")


def migrate_v4(conn, cfg, dry_run, echo):
    if dry_run:
        echo("v4 DB changes:")
        echo("  - new table share_grants (download grants for share links)")
        echo("  - new table backup_runs (\"Back up now\" in the admin dashboard)")
        return
    conn.execute("BEGIN IMMEDIATE")
    for stmt in V4_TABLES:
        conn.execute(stmt)
    conn.execute("PRAGMA user_version = 4")
    conn.execute("COMMIT")
    echo("v4: added share download grants and backup runs")


def migrate_v5(conn, cfg, dry_run, echo):
    if dry_run:
        echo("v5 DB changes:")
        echo("  - new table settings (admin settings such as the URL-download size limit)")
        echo("  - users.fetch_unlimited, shares.login_required")
        return
    conn.execute("BEGIN IMMEDIATE")
    for stmt in V5_STEPS:
        conn.execute(stmt)
    conn.execute("PRAGMA user_version = 5")
    conn.execute("COMMIT")
    echo("v5: added admin settings, URL-download limit exemptions and sign-in-only share links")


def migrate_v6(conn, cfg, dry_run, echo):
    if dry_run:
        echo("v6 DB changes:")
        echo("  - files: trash columns (deleted_at, trash_folder_id, trash_path), upload-link columns")
        echo("  - shares rebuilt so a share can point to a file or a folder (existing links keep working)")
        echo("  - new tables upload_links and events (activity log)")
        return
    # Rebuilding shares drops the old table: with foreign keys on, that would delete every
    # download grant. PRAGMA foreign_keys only changes outside a transaction.
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for stmt in V6_STEPS:
            conn.execute(stmt)
        bad = conn.execute("PRAGMA foreign_key_check").fetchall()
        if bad:
            raise MigrationError(f"Foreign key check failed after the v6 changes: {bad[:5]}")
        conn.execute("PRAGMA user_version = 6")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    echo("v6: added trash, folder sharing, upload links and the activity log")


def migrate_v7(conn, cfg, dry_run, echo):
    if dry_run:
        echo("v7 DB changes:")
        echo("  - new tables devices and pairing_codes (Android app paired with a QR code)")
        return
    conn.execute("BEGIN IMMEDIATE")
    for stmt in V7_STEPS:
        conn.execute(stmt)
    conn.execute("PRAGMA user_version = 7")
    conn.execute("COMMIT")
    echo("v7: added device pairing for the Android app")


def migrate_v8(conn, cfg, dry_run, echo):
    if dry_run:
        echo("v8 DB changes:")
        echo("  - uploads.file_id, uploads.finished_at (finished uploads are remembered for a few days)")
        return
    conn.execute("BEGIN IMMEDIATE")
    for stmt in V8_STEPS:
        conn.execute(stmt)
    conn.execute("PRAGMA user_version = 8")
    conn.execute("COMMIT")
    echo("v8: finished uploads are remembered, so a lost final reply never causes a duplicate")


def migrate_v9(conn, cfg, dry_run, echo):
    if dry_run:
        echo("v9 DB changes:")
        echo("  - users.drive_enabled, users.drive_password_at (network drive)")
        return
    conn.execute("BEGIN IMMEDIATE")
    for stmt in V9_STEPS:
        conn.execute(stmt)
    conn.execute("PRAGMA user_version = 9")
    conn.execute("COMMIT")
    echo("v9: network drive settings")


def migrate_v10(conn, cfg, dry_run, echo):
    if dry_run:
        echo("v10 DB changes:")
        echo("  - pairing_codes.admin, devices.admin (the admin app)")
        return
    conn.execute("BEGIN IMMEDIATE")
    for stmt in V10_STEPS:
        conn.execute(stmt)
    conn.execute("PRAGMA user_version = 10")
    conn.execute("COMMIT")
    echo("v10: admin app pairing")


MIGRATIONS = {2: migrate_v2, 3: migrate_v3, 4: migrate_v4, 5: migrate_v5, 6: migrate_v6, 7: migrate_v7, 8: migrate_v8,
              9: migrate_v9, 10: migrate_v10}


def run(cfg, dry_run=False, echo=print, logger=None):
    conn = connect(cfg["DATABASE"])
    conn.isolation_level = None
    try:
        version = schema_version(conn)
        if version == 0 and not table_exists(conn, "users"):
            echo("Fresh database: nothing to migrate (the app creates the schema on start).")
            return
        if version == 0:
            version = 1  # original Simple Cloud schema
        if version >= LATEST_VERSION:
            echo(f"Database is up to date (schema v{version}).")
            return
        echo(f"Schema v{version} -> v{LATEST_VERSION}{' (dry run, nothing will change)' if dry_run else ''}")
        if not dry_run:
            backup(cfg, echo)
        for target in range(version + 1, LATEST_VERSION + 1):
            MIGRATIONS[target](conn, cfg, dry_run, echo)
        if not dry_run:
            conn.execute("BEGIN IMMEDIATE")
            ensure_admin(conn, logger or _PrintLogger(echo))
            conn.execute("COMMIT")
            echo("Migration complete.")
    finally:
        conn.close()


class _PrintLogger:
    def __init__(self, echo):
        self.warning = echo
