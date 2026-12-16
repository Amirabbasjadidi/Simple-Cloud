"""Many people at once on one SQLite database: 40 users upload in chunks, list, download (resumed,
with Range), make folders, while the nightly database backup runs. A real threaded HTTP server
(each request its own thread and DB connection; at most 16 at a time, as the 4 gunicorn workers ×
4 threads of install.sh; the rest wait their turn, as in gunicorn's queue).

Nothing may fail ("database is locked" or any 5xx), every upload must be in its owner's list, and
the slowest requests stay well under Nginx's 60 s.

Bigger run:  LOAD_USERS=80 LOAD_ROUNDS=20 pytest tests/test_load.py -s
"""
import gc
import os
import sqlite3
import statistics
import threading
import time

import pytest
import requests
from werkzeug.serving import make_server

from conftest import add_user, login
from simplecloud import backup
from simplecloud import db as db_module

USERS = int(os.environ.get("LOAD_USERS", 40))
SLOTS = int(os.environ.get("LOAD_SLOTS", 16))  # install.sh: 4 gunicorn workers × 4 threads
ROUNDS = int(os.environ.get("LOAD_ROUNDS", 3))
CHUNK = 64 * 1024
FILE = os.urandom(4 * CHUNK + 1000)  # 5 chunks


@pytest.fixture
def server(make_app, tmp_path):
    app = make_app(CHUNK_SIZE=CHUNK, DB_BACKUP_FOLDER=str(tmp_path / "backups"))
    slots = threading.BoundedSemaphore(SLOTS)  # like gunicorn: more requests than slots wait their turn

    def limited(environ, start_response):
        with slots:
            return list(app(environ, start_response))
    srv = make_server("127.0.0.1", 0, limited, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_many_users_at_once(server):
    app, base = server
    sessions = []
    for i in range(USERS):
        add_user(app, f"user{i}")
        c = app.test_client()
        assert login(app, c, f"user{i}").json["success"]
        s = requests.Session()
        s.cookies.set("session", c.get_cookie("session").value)
        sessions.append(s)

    times, failures, lock = [], [], threading.Lock()
    start = threading.Barrier(USERS + 2)  # the users, the backup thread and this one

    def call(s, method, path, **kw):
        t = time.perf_counter()
        r = s.request(method, base + path, timeout=60, **kw)
        with lock:
            times.append((time.perf_counter() - t, f"{method} {path.split('?')[0]}"))
            if r.status_code >= 500 or "locked" in r.text[:2000]:
                failures.append(f"{method} {path} → {r.status_code} {r.text[:200]}")
        return r

    def user(i):
        s = sessions[i]
        start.wait()
        try:
            for n in range(ROUNDS):
                folder = call(s, "POST", "/api/folders", json={"name": f"f{n}"}).json()["folder"]["id"]
                up = call(s, "POST", "/api/uploads", json={"name": f"file{n}.bin", "size": len(FILE),
                                                          "folder_id": folder}).json()
                for off in range(0, len(FILE), CHUNK):
                    r = call(s, "PUT", f"/api/uploads/{up['upload_id']}?offset={off}", data=FILE[off:off + CHUNK],
                             headers={"Content-Type": "application/octet-stream"})
                fid = r.json()["file"]["id"]
                call(s, "GET", "/api/files", params={"folder": folder})
                call(s, "GET", "/api/files", params={"sort": "size", "order": "desc"})
                part = call(s, "GET", f"/files/{fid}/download", headers={"Range": f"bytes={2 * CHUNK}-"})
                if part.status_code != 206 or part.content != FILE[2 * CHUNK:]:
                    with lock:
                        failures.append(f"user{i} download of {fid}: {part.status_code}")
        except Exception as e:  # noqa: BLE001  any crash of a user counts as a failure
            with lock:
                failures.append(f"user{i}: {e!r}")

    def backups():
        start.wait()
        with app.app_context():
            for _ in range(int(os.environ.get("LOAD_BACKUPS", 3))):
                backup.create(app.config, db_only=True, echo=lambda *a: None)
                time.sleep(0.5)

    threads = [threading.Thread(target=user, args=(i,)) for i in range(USERS)] + [threading.Thread(target=backups)]
    for t in threads:
        t.start()
    t0 = time.perf_counter()
    start.wait()
    for t in threads:
        t.join()
    took = time.perf_counter() - t0

    slow = sorted(times, reverse=True)[:5]
    times = sorted(t for t, _ in times)
    p95 = times[int(len(times) * 0.95)]
    print(f"\n{USERS} users × {ROUNDS} rounds: {len(times)} requests in {took:.1f} s "
          f"({len(times) / took:.0f}/s), median {statistics.median(times) * 1000:.0f} ms, "
          f"p95 {p95 * 1000:.0f} ms, slowest {times[-1] * 1000:.0f} ms, failures {len(failures)}\n"
          + "slowest: " + ", ".join(f"{what} {t * 1000:.0f} ms" for t, what in slow))
    assert not failures, failures[:10]
    assert len(times) == USERS * ROUNDS * (2 + 5 + 3)  # folder, start, 5 chunks, 2 lists, 1 download
    assert times[-1] < 30  # Nginx gives up after 60 s
    for s in sessions:  # every upload landed, once
        names = sorted(f["name"] for f in s.get(base + "/api/files", params={"q": "file"}).json()["files"])
        assert names == [f"file{n}.bin" for n in range(ROUNDS)]


def test_write_queue_is_always_released(tmp_path):
    """The in-process writer lock (db._Connection) is let go on commit, rollback, a failed or
    autocommit write, close, and a connection simply dropped: else every writer would hang."""
    from simplecloud import db
    path = str(tmp_path / "t.db")
    c = db.connect(path)
    lock = c._writer
    assert db.connect(path)._writer is lock and db.connect(str(tmp_path / "other.db"))._writer is not lock
    c.execute("CREATE TABLE t (x INTEGER UNIQUE)")
    c.commit()

    def free():
        assert lock.acquire(timeout=1), "writer lock still held"
        lock.release()
    c.execute("INSERT INTO t VALUES (1)")
    assert lock.locked()
    c.commit()
    free()
    c.execute("INSERT INTO t VALUES (2)")
    c.rollback()
    free()
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO t VALUES (1)")
    c.rollback()
    free()
    c.execute("SELECT * FROM t").fetchall()  # reads never take it
    assert not lock.locked()
    c.execute("UPDATE t SET x = 3")
    c.close()
    free()
    d = db.connect(path)
    d.execute("UPDATE t SET x = 4")
    del d  # dropped without commit or close (a safety net: the app always closes its connections)
    gc.collect()
    free()
    auto = db.connect(path)
    auto.isolation_level = None
    auto.execute("UPDATE t SET x = 5")  # autocommit: done at once
    free()
    auto.execute("BEGIN IMMEDIATE")
    assert lock.locked()
    auto.execute("COMMIT")
    free()


@pytest.mark.skipif(db_module.fcntl is None, reason="flock is Linux/macOS only")
def test_writers_of_other_processes_wait_their_turn(tmp_path):
    """Gunicorn workers are separate processes: a write lock held in one makes the others queue on
    the flock beside the database (db._WriterLock) instead of SQLite's sleep-and-retry."""
    import subprocess
    import sys
    path = str(tmp_path / "t.db")
    c = db_module.connect(path)
    c.execute("CREATE TABLE t (x INTEGER)")
    c.commit()
    holder = subprocess.Popen([sys.executable, "-c", (
        "import sys, time; from simplecloud import db\n"
        "c = db.connect(sys.argv[1]); c.execute('INSERT INTO t VALUES (1)')\n"
        "print('holding', flush=True); time.sleep(1); c.commit()"), path], stdout=subprocess.PIPE, text=True,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert holder.stdout.readline().strip() == "holding"
    probe = os.open(path + ".writelock", os.O_RDONLY)
    with pytest.raises(BlockingIOError):  # the other process holds the shared lock, not just its own
        db_module.fcntl.flock(probe, db_module.fcntl.LOCK_EX | db_module.fcntl.LOCK_NB)
    os.close(probe)
    c.execute("INSERT INTO t VALUES (2)")  # waits for the other process's commit
    c.commit()
    assert holder.wait() == 0
    assert [r[0] for r in c.execute("SELECT x FROM t ORDER BY x")] == [1, 2]
