"""The network drive's file system: each user's folders and files as a directory tree.

Paths look like /<user_id>/<folder>/.../<file>. Methods follow the high-level FUSE API (the mfusepy
adapter in drive_fuse.py mounts this class unchanged) and raise OSError(errno) on failure; nothing
here imports FUSE, so tests drive it directly.

Everything goes through the same database and storage as the web app: Windows sees what the web
shows, and changes from Windows show up on the web and in the Android app at once.

Writing: an opened file gets a private temp copy next to the uploads (copy-on-write). When the last
handle closes, it becomes a new file (add_file: quota, unique name) or replaces the content of the
existing one (same id, so its share links keep working). Quota is enforced while writing (ENOSPC =
"disk full" on Windows). Deleting moves files to the trash, like the web, except Office/Windows
temp files (~$x.docx, ~WRL0001.tmp), which are removed for good so every save doesn't fill the trash.
"""
import calendar
import contextlib
import errno
import itertools
import os
import re
import shutil
import stat
import threading
import time
import uuid

from . import quota, storage
from flask import g

from .db import connect, get_db
from .drive_helper import ENABLED_WHERE, default_on
from .events import log_event
from .files import add_file, destroy_files, subfolder_ids, thumb_path, trash_files

TEMP_NAME = re.compile(r"(~\$.*|~.*\.tmp|[0-9a-f]{8}\.tmp)", re.IGNORECASE)  # Office lock/temp files
TEMP_SUFFIX = ".drive"  # in-progress writes, under UPLOAD_FOLDER/<user_id>/
_BINARY = getattr(os, "O_BINARY", 0)  # Windows (tests only): no newline translation


def _err(code):
    return OSError(code, os.strerror(code))


def _ts(text):
    try:
        return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return time.time()


class Pending:
    """A file open for writing, shared by all handles open on that path. For an existing file `fd`
    reads the stored file until the first change; only then is the temp copy made (`tmp`)."""

    def __init__(self, uid, folder_id, name, file_id, fd, limit):
        self.uid, self.folder_id, self.name, self.file_id = uid, folder_id, name, file_id
        self.tmp, self.fd, self.limit = None, fd, limit
        self.refs, self.dirty, self.deleted = 0, file_id is None, False

    @property
    def key(self):
        return self.uid, self.folder_id, self.name


class DriveFS:
    # Times are in seconds: no `use_ns` (with it mfusepy reads st_mtime as nanoseconds -> 1970 in Windows).

    def __init__(self, app):
        self.app = app
        self.lock = threading.RLock()
        self.pending = {}  # (uid, folder_id, name) -> Pending
        self.handles = {}  # fh -> (fd, Pending or None)
        self.fhs = itertools.count(1)
        self.owner = (os.getuid(), os.getgid()) if hasattr(os, "getuid") else (0, 0)
        self.local = threading.local()  # one database connection per FUSE thread

    # ---------------------------------------------------------------- lookup

    @contextlib.contextmanager
    def _ctx(self):
        """App context with this thread's database connection, kept open between calls: opening one per
        call made every getattr (Samba asks after each write) cost about a millisecond."""
        with self.app.app_context():
            db = getattr(self.local, "db", None)
            if db is None:
                db = self.local.db = connect(self.app.config["DATABASE"])
            g.db = db
            try:
                yield
            finally:
                if db.in_transaction:
                    db.rollback()
                g.pop("db", None)  # not closed by the app context's teardown

    def _user(self, db, part):
        """(id, username) of a user with the drive on, or ENOENT."""
        if not part.isdigit():
            raise _err(errno.ENOENT)
        row = db.execute(f"SELECT id, username FROM users WHERE id = ? AND {ENABLED_WHERE}",
                         (int(part), default_on(db))).fetchone()
        if row is None:
            raise _err(errno.ENOENT)
        return row["id"], row["username"]

    def _child(self, db, uid, folder_id, name):
        """('dir', folder_row) | ('pending', Pending) | ('file', file_row) | None."""
        row = db.execute("SELECT * FROM folders WHERE user_id = ? AND parent_id IS ? AND name = ?",
                         (uid, folder_id, name)).fetchone()
        if row is not None:
            return "dir", row
        p = self.pending.get((uid, folder_id, name))
        if p is not None:
            return "pending", p
        row = db.execute("SELECT * FROM files WHERE user_id = ? AND folder_id IS ? AND name = ? "
                         "AND deleted_at IS NULL", (uid, folder_id, name)).fetchone()
        return ("file", row) if row is not None else None

    def _resolve(self, db, path):
        """(uid, username, kind, obj). kind: 'root' (obj None), 'home' (obj None), 'dir', 'file', 'pending'."""
        parts = [p for p in path.split("/") if p]
        if not parts:
            return None, None, "root", None
        uid, username = self._user(db, parts[0])
        kind, obj, folder_id = "home", None, None
        for i, name in enumerate(parts[1:]):
            if kind not in ("home", "dir"):
                raise _err(errno.ENOTDIR)
            found = self._child(db, uid, folder_id, name)
            if found is None:
                raise _err(errno.ENOENT)
            kind, obj = found
            folder_id = obj["id"] if kind == "dir" else None
        return uid, username, kind, obj

    def _parent(self, db, path):
        """(uid, username, folder_id, name) for creating `path`; the parent must be a folder."""
        head, name = path.rstrip("/").rsplit("/", 1)
        uid, username, kind, obj = self._resolve(db, head or "/")
        if kind == "root":
            raise _err(errno.EACCES)
        if kind not in ("home", "dir"):
            raise _err(errno.ENOTDIR)
        if storage.clean_name(name, default="") != name:
            raise _err(errno.EINVAL)
        return uid, username, (obj["id"] if kind == "dir" else None), name

    # ---------------------------------------------------------------- read side

    def _dir_attrs(self, when):
        return dict(st_mode=stat.S_IFDIR | 0o755, st_nlink=2, st_uid=self.owner[0], st_gid=self.owner[1],
                    st_mtime=when, st_ctime=when, st_atime=when)

    def getattr(self, path, fh=None):
        with self.lock:
            p = self.handles.get(fh, (None, None))[1] if fh else None
            if p is not None:  # a file open for writing: its temp file answers, no database needed
                return self._file_attrs(os.fstat(p.fd).st_size, time.time())
        with self.lock, self._ctx():
            uid, _, kind, obj = self._resolve(get_db(), path)
            if kind in ("root", "home"):
                return self._dir_attrs(time.time())
            if kind == "dir":
                return self._dir_attrs(_ts(obj["created_at"]))
            if kind == "pending":
                return self._file_attrs(os.fstat(obj.fd).st_size, time.time())
            return self._file_attrs(obj["size"], _ts(obj["created_at"]))

    def _file_attrs(self, size, when):
        return dict(st_mode=stat.S_IFREG | 0o644, st_nlink=1, st_size=size, st_uid=self.owner[0],
                    st_gid=self.owner[1], st_mtime=when, st_ctime=when, st_atime=when)

    def readdir(self, path, fh):
        with self.lock, self._ctx():
            db = get_db()
            uid, _, kind, obj = self._resolve(db, path)
            if kind == "root":
                on = default_on(db)
                return [".", ".."] + [str(r[0]) for r in db.execute(
                    f"SELECT id FROM users WHERE {ENABLED_WHERE}", (on,))]
            if kind not in ("home", "dir"):
                raise _err(errno.ENOTDIR)
            fid = obj["id"] if kind == "dir" else None
            names = [r[0] for r in db.execute("SELECT name FROM folders WHERE user_id = ? AND parent_id IS ?",
                                              (uid, fid))]
            names += [n for (u, f, n) in self.pending if u == uid and f == fid]
            names += [r[0] for r in db.execute("SELECT name FROM files WHERE user_id = ? AND folder_id IS ? "
                                               "AND deleted_at IS NULL", (uid, fid))]
            # shortcut: a file named like a folder next to it (possible on the web) is hidden here;
            # rename one of them on the web to see both.
            return [".", ".."] + list(dict.fromkeys(names))

    def statfs(self, path):
        with self._ctx():
            st = os.statvfs(self.app.config["UPLOAD_FOLDER"])
            parts = [p for p in path.split("/") if p]
            info = dict(f_bsize=st.f_bsize, f_frsize=st.f_frsize, f_blocks=st.f_blocks, f_bfree=st.f_bfree,
                        f_bavail=st.f_bavail, f_files=st.f_files, f_ffree=st.f_ffree, f_namemax=255)
            if parts and parts[0].isdigit():
                u = quota.usage(get_db(), int(parts[0]))
                if u["quota"] is not None:  # Windows shows the quota as the drive's size
                    used = u["used"] + u["reserved"]
                    free = min(max(0, u["quota"] - used) // st.f_frsize, st.f_bavail)
                    info.update(f_blocks=u["quota"] // st.f_frsize, f_bfree=free, f_bavail=free)
            return info

    # ---------------------------------------------------------------- handles

    def _new_fh(self, fd, pending=None):
        fh = next(self.fhs)
        self.handles[fh] = (fd, pending)
        if pending is not None:
            pending.refs += 1
        return fh

    def _start_write(self, db, uid, folder_id, name, row):
        """A Pending for a new, empty file (row None) or for changing an existing one."""
        left = quota.remaining(db, uid)
        if row is None:
            p = Pending(uid, folder_id, name, None, None, left)
            self._materialize(p, copy=False)
        else:
            fd = os.open(storage.abs_path(row["stored_name"]), os.O_RDONLY | _BINARY)
            p = Pending(uid, folder_id, name, row["id"], fd, None if left is None else left + row["size"])
        self.pending[p.key] = p
        return p

    def _materialize(self, p, copy=True):
        """Give `p` its own writable temp file (a copy of the stored file unless `copy` is False)."""
        with self.lock:
            if p.tmp is not None:
                return
            tmp = storage.abs_path(f"{int(p.uid)}/{uuid.uuid4().hex}{TEMP_SUFFIX}", self.app.config["UPLOAD_FOLDER"])
            os.makedirs(os.path.dirname(tmp), exist_ok=True)
            fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_TRUNC | _BINARY, 0o640)
            if copy and p.fd is not None:
                with os.fdopen(os.dup(p.fd), "rb") as src, os.fdopen(os.dup(fd), "wb") as dst:
                    src.seek(0)
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            if p.fd is not None:
                os.close(p.fd)
            p.tmp, p.fd = tmp, fd

    def create(self, path, mode, fi=None):
        with self.lock, self._ctx():
            db = get_db()
            uid, _, folder_id, name = self._parent(db, path)
            found = self._child(db, uid, folder_id, name)
            if found and found[0] == "dir":
                raise _err(errno.EISDIR)
            if found and found[0] == "pending":
                p = found[1]
                self._materialize(p, copy=False)
                os.ftruncate(p.fd, 0)
            else:
                p = self._start_write(db, uid, folder_id, name, None)
                if found:  # O_CREAT on an existing file: overwrite it, keeping its id
                    p.file_id = found[1]["id"]
                    p.limit = None if p.limit is None else p.limit + found[1]["size"]
            p.dirty = True
            return self._new_fh(None, p)

    def open(self, path, flags):
        writing = flags & (os.O_WRONLY | os.O_RDWR) or flags & os.O_TRUNC
        with self.lock, self._ctx():
            db = get_db()
            uid, _, kind, obj = self._resolve(db, path)
            if kind in ("root", "home", "dir"):
                raise _err(errno.EISDIR)
            if kind == "file" and not writing:
                return self._new_fh(os.open(storage.abs_path(obj["stored_name"]), os.O_RDONLY | _BINARY))
            if kind == "file":
                obj = self._start_write(db, uid, obj["folder_id"], obj["name"], obj)
            if flags & os.O_TRUNC:
                self._materialize(obj, copy=False)
                obj.dirty = True
            return self._new_fh(None, obj)

    def _fd(self, fh):
        fd, p = self.handles[fh]
        return fd if p is None else p.fd

    def read(self, path, size, offset, fh):
        return os.pread(self._fd(fh), size, offset)

    def write(self, path, data, offset, fh):
        p = self.handles[fh][1]
        if p is None:
            raise _err(errno.EBADF)
        if p.limit is not None and offset + len(data) > p.limit:
            raise _err(errno.ENOSPC)
        self._materialize(p)
        p.dirty = True
        return os.pwrite(p.fd, data, offset)

    def truncate(self, path, length, fh=None):
        with self.lock, self._ctx():
            if fh is not None and self.handles[fh][1] is not None:
                p = self.handles[fh][1]
            else:
                db = get_db()
                uid, _, kind, obj = self._resolve(db, path)
                if kind not in ("file", "pending"):
                    raise _err(errno.EISDIR)
                p = obj if kind == "pending" else self._start_write(db, uid, obj["folder_id"], obj["name"], obj)
            if p.limit is not None and length > p.limit:
                raise _err(errno.ENOSPC)
            self._materialize(p, copy=length > 0)
            os.ftruncate(p.fd, length)
            p.dirty = True
            if p.refs == 0:  # truncate without an open handle: done now
                self._commit(p)

    def flush(self, path, fh):
        return 0

    def fsync(self, path, datasync, fh):
        os.fsync(self._fd(fh))

    def release(self, path, fh):
        with self.lock:
            fd, p = self.handles.pop(fh)
            if p is None:
                os.close(fd)
                return
            p.refs -= 1
            if p.refs == 0:
                with self._ctx():
                    self._commit(p)

    def _commit(self, p):
        """Last handle closed: the temp copy becomes the file (or is dropped)."""
        if self.pending.get(p.key) is p:
            del self.pending[p.key]
        os.close(p.fd)
        if p.deleted or not p.dirty:
            if p.tmp:
                storage.remove_quietly(p.tmp)
            return
        db = get_db()
        username = db.execute("SELECT username FROM users WHERE id = ?", (p.uid,)).fetchone()
        try:
            old = db.execute("SELECT * FROM files WHERE id = ? AND deleted_at IS NULL", (p.file_id,)).fetchone() \
                if p.file_id else None
            if old is None:
                file_id, name = add_file(db, p.uid, p.name, lambda dest: os.replace(p.tmp, dest), p.folder_id)
                log_event("drive_upload", user=username and username[0], file_id=file_id, name=name)
                return
            stored = storage.new_stored_name(p.uid)
            dest = storage.prepare_path(stored)
            os.replace(p.tmp, dest)
            size = os.path.getsize(dest)
            try:
                db.execute("BEGIN IMMEDIATE")
                quota.check(db, p.uid, size - old["size"])
                db.execute("UPDATE files SET stored_name = ?, size = ?, created_at = CURRENT_TIMESTAMP WHERE id = ?",
                           (stored, size, old["id"]))
                db.commit()
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                storage.remove_quietly(dest)
                raise
            storage.remove_quietly(storage.abs_path(old["stored_name"]))
            storage.remove_quietly(thumb_path(old["stored_name"]))
            log_event("drive_update", user=username and username[0], file_id=old["id"], name=old["name"])
        except Exception:  # nobody to report to: closing a file can't fail on the client
            storage.remove_quietly(p.tmp)
            self.app.logger.exception("network drive: could not save %s for user %s", p.name, p.uid)

    # ---------------------------------------------------------------- namespace changes

    def _remove_file(self, db, uid, username, row):
        if TEMP_NAME.fullmatch(row["name"]):
            destroy_files(db, [row])
        else:
            trash_files(db, uid, [row])
            db.commit()
            log_event("drive_delete", user=username, file_id=row["id"], name=row["name"])

    def unlink(self, path):
        with self.lock, self._ctx():
            db = get_db()
            self._drop(db, *self._resolve(db, path))

    def _drop(self, db, uid, username, kind, obj):
        """Take a file off its name (unlink, or replaced by a rename); open handles keep reading it."""
        if kind == "pending":
            obj.deleted = True
            del self.pending[obj.key]
            if obj.file_id:  # an existing file open for writing: delete it as well
                row = db.execute("SELECT * FROM files WHERE id = ? AND deleted_at IS NULL", (obj.file_id,)).fetchone()
                if row is not None:
                    self._remove_file(db, uid, username, row)
        elif kind == "file":
            self._remove_file(db, uid, username, obj)
        else:
            raise _err(errno.EISDIR)

    def mkdir(self, path, mode):
        with self.lock, self._ctx():
            db = get_db()
            uid, username, folder_id, name = self._parent(db, path)
            if self._child(db, uid, folder_id, name):
                raise _err(errno.EEXIST)
            cur = db.execute("INSERT INTO folders (user_id, parent_id, name) VALUES (?, ?, ?)", (uid, folder_id, name))
            db.commit()
            log_event("drive_folder_create", user=username, folder_id=cur.lastrowid, name=name)

    def rmdir(self, path):
        with self.lock, self._ctx():
            db = get_db()
            uid, username, kind, obj = self._resolve(db, path)
            if kind != "dir":
                raise _err(errno.ENOTDIR if kind in ("file", "pending") else errno.EACCES)
            fid = obj["id"]
            if db.execute("SELECT 1 FROM folders WHERE parent_id = ?", (fid,)).fetchone() or \
                    db.execute("SELECT 1 FROM files WHERE folder_id = ? AND deleted_at IS NULL", (fid,)).fetchone() or \
                    any(f == fid for (_, f, _) in self.pending):
                raise _err(errno.ENOTEMPTY)
            db.execute("DELETE FROM folders WHERE id = ?", (fid,))
            db.commit()
            log_event("drive_folder_delete", user=username, folder_id=fid, name=obj["name"])

    def rename(self, old, new):
        with self.lock, self._ctx():
            db = get_db()
            uid, username, kind, obj = self._resolve(db, old)
            if kind in ("root", "home"):
                raise _err(errno.EACCES)
            nuid, _, folder_id, name = self._parent(db, new)
            if nuid != uid:
                raise _err(errno.EXDEV)
            target = self._child(db, uid, folder_id, name)
            if target is not None and (target[1] is obj or (kind != "pending" and target[0] == kind
                                                              and target[1]["id"] == obj["id"])):
                return  # same item
            if target is not None:
                if target[0] == "dir" or kind == "dir":
                    raise _err(errno.EEXIST)
                # Office: the new version replaces the old one, even while Word still has it open.
                self._drop(db, uid, username, *target)
            if kind == "pending":
                del self.pending[obj.key]
                obj.folder_id, obj.name = folder_id, name
                self.pending[obj.key] = obj
                if obj.file_id:  # an existing file open for writing: its row moves with it
                    db.execute("UPDATE files SET name = ?, folder_id = ?, mime_type = ? WHERE id = ? "
                               "AND deleted_at IS NULL", (name, folder_id, storage.guess_mime(name), obj.file_id))
                    db.commit()
                    log_event("drive_file_update", user=username, file_id=obj.file_id, name=name, folder_id=folder_id)
            elif kind == "file":
                db.execute("UPDATE files SET name = ?, folder_id = ?, mime_type = ? WHERE id = ?",
                           (name, folder_id, storage.guess_mime(name), obj["id"]))
                db.commit()
                log_event("drive_file_update", user=username, file_id=obj["id"], name=name, folder_id=folder_id)
            else:
                if folder_id is not None and folder_id in subfolder_ids(db, obj["id"]):
                    raise _err(errno.EINVAL)  # into itself
                db.execute("UPDATE folders SET name = ?, parent_id = ? WHERE id = ?", (name, folder_id, obj["id"]))
                db.commit()
                log_event("drive_folder_update", user=username, folder_id=obj["id"], name=name, parent_id=folder_id)

    # Windows sets times and attributes freely; they have nowhere to go.
    def utimens(self, path, times=None):
        return 0

    def chmod(self, path, mode):
        return 0

    def chown(self, path, uid, gid):
        return 0


def remove_leftovers(upload_folder):
    """Temp copies from a previous run (crash or restart) are never committed: delete them."""
    for d in os.listdir(upload_folder):
        sub = os.path.join(upload_folder, d)
        if d.isdigit() and os.path.isdir(sub):
            for f in os.listdir(sub):
                if f.endswith(TEMP_SUFFIX):
                    storage.remove_quietly(os.path.join(sub, f))
