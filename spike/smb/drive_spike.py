"""Phase 0 spike: show one Simple Cloud user's files as a folder tree over FUSE, for Samba.

Throwaway code to answer three questions before the real work: does Samba serve a FUSE view
built from the database, how fast is it, and how do Windows/Office behave on it.

/<mount>/<username>/...          read-only view of the user's folders and files (from the DB)
/<mount>/<username>/_scratch/... writable passthrough to a scratch dir, for write/Office tests

The database is opened read-only; nothing in the cloud is ever changed.
"""
import argparse
import calendar
import errno
import os
import sqlite3
import stat
import sys
import threading
import time

try:
    from mfusepy import FUSE, FuseOSError, Operations  # libfuse3
except ImportError:
    from fuse import FUSE, FuseOSError, Operations  # fusepy, libfuse2

SCRATCH = "_scratch"


def _ts(text):
    try:
        return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return time.time()


class DriveSpike(Operations):
    def __init__(self, db, uploads, scratch, username):
        self.db_path, self.uploads, self.scratch, self.username = db, uploads, scratch, username
        self.local = threading.local()
        os.makedirs(scratch, exist_ok=True)
        row = self.db().execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            sys.exit(f"no such cloud user: {username}")
        self.uid = row[0]
        self.mounted_at = time.time()

    def db(self):
        conn = getattr(self.local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, check_same_thread=False)
            self.local.conn = conn
        return conn

    # ---- path resolution -------------------------------------------------------------
    def _split(self, path):
        parts = [p for p in path.split("/") if p]
        if not parts or parts[0] != self.username:
            return None, parts
        return parts[1:], parts

    def _scratch_path(self, rest):
        return os.path.join(self.scratch, *rest[1:]) if rest and rest[0] == SCRATCH else None

    def _children(self, folder_id):
        """(folders, files) of a folder; a file whose name clashes with a folder is hidden."""
        db = self.db()
        folders = {n: (i, c) for i, n, c in db.execute(
            "SELECT id, name, created_at FROM folders WHERE user_id = ? AND parent_id IS ?",
            (self.uid, folder_id))}
        files = {}
        for i, n, s, c, sn in db.execute(
                "SELECT id, name, size, created_at, stored_name FROM files "
                "WHERE user_id = ? AND folder_id IS ? AND deleted_at IS NULL", (self.uid, folder_id)):
            if n not in folders and n != SCRATCH:
                files[n] = (i, s, c, sn)
        return folders, files

    def _lookup(self, rest):
        """('dir', folder_id, created) or ('file', size, created, stored_name)."""
        folder_id, created = None, None
        for i, name in enumerate(rest):
            folders, files = self._children(folder_id)
            if name in folders:
                folder_id, created = folders[name]
            elif name in files and i == len(rest) - 1:
                _, size, c, sn = files[name]
                return ("file", size, c, sn)
            else:
                raise FuseOSError(errno.ENOENT)
        return ("dir", folder_id, created)

    # ---- read side -----------------------------------------------------------------------
    def getattr(self, path, fh=None):
        rest, parts = self._split(path)
        if not parts:
            return dict(st_mode=stat.S_IFDIR | 0o755, st_nlink=2, st_mtime=self.mounted_at,
                        st_ctime=self.mounted_at, st_atime=self.mounted_at)
        if rest is None:
            raise FuseOSError(errno.ENOENT)
        sp = self._scratch_path(rest)
        if sp is not None:
            st = os.lstat(sp)
            return {k: getattr(st, k) for k in ("st_mode", "st_nlink", "st_size", "st_mtime",
                                                 "st_ctime", "st_atime", "st_uid", "st_gid")}
        kind = self._lookup(rest)
        if kind[0] == "dir":
            t = _ts(kind[2]) if kind[2] else self.mounted_at
            return dict(st_mode=stat.S_IFDIR | 0o755, st_nlink=2, st_mtime=t, st_ctime=t, st_atime=t)
        t = _ts(kind[2])
        return dict(st_mode=stat.S_IFREG | 0o444, st_nlink=1, st_size=kind[1],
                    st_mtime=t, st_ctime=t, st_atime=t)

    def readdir(self, path, fh):
        rest, parts = self._split(path)
        if not parts:
            return [".", "..", self.username]
        sp = self._scratch_path(rest)
        if sp is not None:
            return [".", ".."] + os.listdir(sp)
        kind = self._lookup(rest)
        if kind[0] != "dir":
            raise FuseOSError(errno.ENOTDIR)
        folders, files = self._children(kind[1])
        extra = [SCRATCH] if not rest else []
        return [".", ".."] + extra + list(folders) + list(files)

    def open(self, path, flags):
        rest, _ = self._split(path)
        if rest is None:
            raise FuseOSError(errno.ENOENT)
        sp = self._scratch_path(rest)
        if sp is not None:
            return os.open(sp, flags)
        if flags & (os.O_WRONLY | os.O_RDWR):
            raise FuseOSError(errno.EROFS)
        kind = self._lookup(rest)
        if kind[0] != "file":
            raise FuseOSError(errno.EISDIR)
        return os.open(os.path.join(self.uploads, kind[3]), os.O_RDONLY)

    def read(self, path, size, offset, fh):
        return os.pread(fh, size, offset)

    def release(self, path, fh):
        os.close(fh)

    def statfs(self, path):
        st = os.statvfs(self.uploads)
        return {k: getattr(st, k) for k in ("f_bsize", "f_frsize", "f_blocks", "f_bfree",
                                             "f_bavail", "f_files", "f_ffree", "f_namemax")}

    # ---- write side: only inside _scratch ------------------------------------------------
    def _sp(self, path):
        rest, _ = self._split(path)
        sp = self._scratch_path(rest) if rest is not None else None
        if sp is None:
            raise FuseOSError(errno.EROFS)
        return sp

    def create(self, path, mode, fi=None):
        return os.open(self._sp(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)

    def write(self, path, data, offset, fh):
        return os.pwrite(fh, data, offset)

    def truncate(self, path, length, fh=None):
        os.truncate(self._sp(path), length)

    def flush(self, path, fh):
        return 0

    def fsync(self, path, datasync, fh):
        os.fsync(fh)

    def unlink(self, path):
        os.unlink(self._sp(path))

    def mkdir(self, path, mode):
        os.mkdir(self._sp(path))

    def rmdir(self, path):
        os.rmdir(self._sp(path))

    def rename(self, old, new):
        os.replace(self._sp(old), self._sp(new))

    def utimens(self, path, times=None):
        os.utime(self._sp(path), times)

    def chmod(self, path, mode):
        self._sp(path)  # accepted and ignored

    def chown(self, path, uid, gid):
        self._sp(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--uploads", required=True)
    ap.add_argument("--scratch", required=True)
    ap.add_argument("--user", required=True, help="cloud username to expose")
    ap.add_argument("mount")
    a = ap.parse_args()
    FUSE(DriveSpike(a.db, a.uploads, a.scratch, a.user), a.mount, foreground=True,
         allow_other=True, nothreads=False)


if __name__ == "__main__":
    main()
