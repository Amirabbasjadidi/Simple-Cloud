#!/usr/bin/env bash
# Phase 0 spike for the SMB network drive. Throwaway; nothing here is part of Simple Cloud.
#
#   sudo bash spike/smb/setup.sh <cloud-username>     set up \\<server>\<cloud-username>
#   sudo bash spike/smb/setup.sh --bench              server-side read/write speed through FUSE
#   sudo bash spike/smb/setup.sh --remove             undo everything this script did
#
# The cloud database is opened READ-ONLY. Writes are only possible in <share>\_scratch, which is a
# plain folder under /var/tmp/sc-spike-scratch, not the cloud.
# Optional: PIP_INDEX=http://mirror/simple to install mfusepy from a PyPI mirror.
set -euo pipefail

ENV_FILE=/etc/simplecloud.env
BASE=/opt/sc-spike
MNT=/mnt/sc-spike
SCRATCH=/var/tmp/sc-spike-scratch
SMB_INC=/etc/samba/sc-spike.conf
SMB_MAP=/etc/samba/sc-spike.map
UNIT=sc-spike-fuse
STATE=$BASE/user
HERE=$(cd "$(dirname "$0")" && pwd)

log() { printf '\n== %s\n' "$*"; }
die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run with sudo"
env_value() { grep "^$1=" "$ENV_FILE" 2>/dev/null | tail -n1 | cut -d= -f2-; }

remove() {
    log "Removing the spike"
    systemctl stop "$UNIT" 2>/dev/null || true
    systemctl reset-failed "$UNIT" 2>/dev/null || true
    umount -l "$MNT" 2>/dev/null || true
    if [ -f "$STATE" ]; then
        u="sc_$(cat "$STATE")"
        smbpasswd -x "$u" >/dev/null 2>&1 || true
        userdel "$u" 2>/dev/null || true
    fi
    sed -i "\#^include = $SMB_INC\$#d" /etc/samba/smb.conf 2>/dev/null || true
    rm -f "$SMB_INC" "$SMB_MAP"
    rm -rf "$BASE" "$SCRATCH"
    rmdir "$MNT" 2>/dev/null || true
    systemctl reload smbd 2>/dev/null || true
    echo "Done. The samba/fuse3 packages were left installed (apt remove samba fuse3 to drop them)."
}

bench() {
    [ -f "$STATE" ] || die "run setup first"
    user=$(cat "$STATE")
    log "Read speed: the largest cloud file, through FUSE"
    big=$(find "$MNT/$user" -path "$MNT/$user/_scratch" -prune -o -type f -printf '%s\t%p\n' 2>/dev/null \
          | sort -n | tail -n1 | cut -f2-)
    [ -n "$big" ] || die "the user has no files to read"
    echo "$big"
    sync; echo 3 > /proc/sys/vm/drop_caches
    dd if="$big" of=/dev/null bs=1M status=progress 2>&1 | tail -n1
    log "Write speed: 1 GiB into _scratch, through FUSE"
    dd if=/dev/zero of="$MNT/$user/_scratch/bench.bin" bs=1M count=1024 conv=fsync status=progress 2>&1 | tail -n1
    rm -f "$MNT/$user/_scratch/bench.bin"
}

case "${1:-}" in
    --remove) remove; exit 0 ;;
    --bench) bench; exit 0 ;;
    ""|-*) sed -n '2,11p' "$0"; exit 1 ;;
esac
CLOUD_USER=$1
[[ "$CLOUD_USER" =~ ^[A-Za-z0-9._-]{1,28}$ ]] || die "username must be ASCII letters/digits/._- for the spike"
[ -f "$STATE" ] && die "already set up for $(cat "$STATE"); run --remove first"

DB=$(env_value DATABASE); UPLOADS=$(env_value UPLOAD_FOLDER)
[ -f "$DB" ] && [ -d "$UPLOADS" ] || die "DATABASE/UPLOAD_FOLDER not found via $ENV_FILE"

if [ -f /etc/samba/smb.conf ] && grep -Eiq '^[[:space:]]*username map[[:space:]]*=' /etc/samba/smb.conf; then
    die "smb.conf already sets 'username map'; the spike won't touch an existing Samba setup"
fi
if [ -f /etc/samba/smb.conf ] && grep -q "^\[$CLOUD_USER\]" /etc/samba/smb.conf; then
    die "smb.conf already has a share named [$CLOUD_USER]"
fi

log "Installing samba, fuse3"
DEBIAN_FRONTEND=noninteractive apt-get install -y -q samba fuse3 python3-venv >/dev/null

log "Installing the FUSE library"
mkdir -p "$BASE"
python3 -m venv "$BASE/venv"
if "$BASE/venv/bin/pip" install -q ${PIP_INDEX:+--index-url "$PIP_INDEX" --trusted-host "$(echo "$PIP_INDEX" | cut -d/ -f3 | cut -d: -f1)"} mfusepy; then
    PY="$BASE/venv/bin/python"; echo "using mfusepy (libfuse3)"
else
    echo "mfusepy not available; falling back to Ubuntu's python3-fusepy (libfuse2)"
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-fusepy >/dev/null
    PY=python3
fi
cp "$HERE/drive_spike.py" "$BASE/"
echo "$CLOUD_USER" > "$STATE"

log "Starting the FUSE view at $MNT/$CLOUD_USER"
mkdir -p "$MNT" "$SCRATCH"
systemd-run --unit "$UNIT" --description "Simple Cloud SMB spike" \
    "$PY" "$BASE/drive_spike.py" --db "$DB" --uploads "$UPLOADS" --scratch "$SCRATCH" --user "$CLOUD_USER" "$MNT"
for _ in $(seq 20); do mountpoint -q "$MNT" && break; sleep 0.5; done
mountpoint -q "$MNT" || { journalctl -u "$UNIT" --no-pager | tail -n 20; die "FUSE did not mount"; }
ls -la "$MNT/$CLOUD_USER" | head -n 15

log "Samba: Linux user sc_$CLOUD_USER (no login), share [$CLOUD_USER]"
id "sc_$CLOUD_USER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "sc_$CLOUD_USER"
echo "sc_$CLOUD_USER = $CLOUD_USER" > "$SMB_MAP"
cat > "$SMB_INC" <<EOF
[global]
   username map = $SMB_MAP

[$CLOUD_USER]
   path = $MNT/$CLOUD_USER
   valid users = sc_$CLOUD_USER
   read only = no
   browseable = no
   store dos attributes = no
   ea support = no
   map archive = no
   kernel oplocks = no
   veto files = /Thumbs.db/desktop.ini/.DS_Store/
   delete veto files = yes
EOF
grep -qx "include = $SMB_INC" /etc/samba/smb.conf || echo "include = $SMB_INC" >> /etc/samba/smb.conf
testparm -s >/dev/null 2>&1 || { testparm -s 2>&1 | tail -n 5; die "testparm rejected the config"; }
echo "Choose the network-drive password for $CLOUD_USER:"
smbpasswd -a "sc_$CLOUD_USER"
systemctl enable --now smbd >/dev/null 2>&1 || true
systemctl reload smbd

log "Ready"
echo "On Windows:  \\\\$(hostname -I | awk '{print $1}')\\$CLOUD_USER   (or \\\\cloud.lan\\$CLOUD_USER)"
echo "Sign in as:  $CLOUD_USER  with the password you just chose"
echo "Then run spike/smb/windows-test.ps1 on the Windows PC, and 'sudo bash $0 --bench' here."
