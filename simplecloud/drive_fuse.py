"""Mount the network drive's view of every user's files at DRIVE_MOUNT, for Samba to serve.

Run by simplecloud-drive.service as the app's own user: `python -m simplecloud.drive_fuse`.
"""
import os
import sys

from mfusepy import FUSE, Operations

from . import create_app
from .drive_fs import DriveFS, remove_leftovers


class DriveOps(DriveFS, Operations):
    """DriveFS already speaks the high-level FUSE API; Operations adds defaults for the rest (xattrs...)."""


def main():
    app = create_app()
    mount = app.config["DRIVE_MOUNT"]
    if not mount:
        sys.exit("DRIVE_MOUNT is not set (install with --network-drive).")
    os.makedirs(mount, exist_ok=True)
    remove_leftovers(app.config["UPLOAD_FOLDER"])
    app.logger.info("network drive: mounting at %s", mount)
    # allow_other: smbd (root, then the app user) reaches the mount; DATA_DIR's 0750 keeps other local
    # users out. Short caches so changes made on the web show up on Windows within a second or two.
    FUSE(DriveOps(app), mount, foreground=True, nothreads=False, allow_other=True,
         attr_timeout=1, entry_timeout=1, fsname="simplecloud")


if __name__ == "__main__":
    main()
