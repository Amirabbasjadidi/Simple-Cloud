"""With X_ACCEL_PREFIX (install.sh + Nginx) the app checks access and Nginx sends the bytes."""
import os

import pytest

from conftest import upload
from test_shares import make_share, token
from test_stream import link, path_of

MOVIE = bytes(range(256)) * 40


@pytest.fixture
def app(make_app):
    return make_app(X_ACCEL_PREFIX="/_files/")


def on_disk(app, accel_path):
    """The file Nginx would send for an X-Accel-Redirect value (alias = UPLOAD_FOLDER)."""
    policy, stored = accel_path.removeprefix("/_files/").split("/", 1)
    with open(os.path.join(app.config["UPLOAD_FOLDER"], stored), "rb") as f:
        return policy, f.read()


def test_nginx_sends_downloads_previews_and_streams(app, two_users):
    alice, bob = two_users
    fid = upload(alice, "فیلم.mkv", MOVIE).json["id"]
    r = alice.get(f"/files/{fid}/download", headers={"Range": "bytes=0-9"})
    assert r.status_code == 200 and r.data == b""  # Nginx handles Range, not the app
    assert on_disk(app, r.headers["X-Accel-Redirect"]) == ("sandbox", MOVIE)
    assert r.headers["Content-Disposition"].startswith("attachment") and "filename*=UTF-8''" in r.headers["Content-Disposition"]
    assert "sandbox" in r.headers["Content-Security-Policy"]
    assert bob.get(f"/files/{fid}/download").status_code == 404  # still checked by the app

    pdf = upload(alice, "a.pdf", b"%PDF-1").json["id"]
    r = alice.get(f"/files/{pdf}/preview")
    assert r.headers["Content-Type"] == "application/pdf" and on_disk(app, r.headers["X-Accel-Redirect"]) == ("pdf", b"%PDF-1")
    r = alice.get(f"/files/{pdf}/preview?raw=1")
    assert "Content-Disposition" not in r.headers and r.headers["X-Accel-Redirect"].startswith("/_files/pdf/")

    player = app.test_client()
    r = player.get(path_of(link(alice, fid).json["url"]))
    assert r.status_code == 200 and on_disk(app, r.headers["X-Accel-Redirect"]) == ("sandbox", MOVIE)


def test_share_download_keeps_its_cookie(app, two_users):
    alice, _ = two_users
    _, share = make_share(alice, max_downloads=2)
    r = app.test_client().get(f"/s/{token(share)}/download")
    assert on_disk(app, r.headers["X-Accel-Redirect"]) == ("sandbox", b"%PDF-data")  # a download, not the PDF viewer
    assert "Set-Cookie" in r.headers  # Nginx passes Set-Cookie through with X-Accel-Redirect
