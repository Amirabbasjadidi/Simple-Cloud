#!/usr/bin/env bash
# Simple Cloud installer for Debian/Ubuntu. Safe to re-run (idempotent): it updates the code,
# keeps existing secrets/config/data, runs database migrations (with backup) and restarts.
#
#   sudo ./install.sh [options]
#
# Options:
#   --dir PATH            code location (default /opt/simplecloud)
#   --data-dir PATH       database, uploads, backups (default /var/lib/simplecloud)
#   --repo URL            git repository (default https://github.com/Amirabbasjadidi/Simple-Cloud.git)
#   --branch NAME         git branch (default main)
#   --domain NAME         server_name for Nginx, e.g. cloud.local (default: catch-all)
#   --pip-index URL       PyPI mirror for pip (e.g. http://mirror.local/simple)
#   --backup-timer        daily DATABASE-ONLY backup at 03:00 via a systemd timer
#   --backup-keep N       database backups kept by the timer (default 14; remembered)
#   --backup-dir PATH     where database backups go, e.g. another disk or a mounted NAS
#                         (default DATA_DIR/backups; remembered)
#   --upgrade             also run `apt upgrade`
#   --import-from PATH    copy database.db and uploads/ from an old install (only into an empty data dir)
#   --workers N           gunicorn workers (default 4)
#   --network-drive       Windows network drive (SMB) \\server\username for each user (remembered)
#   -h, --help
set -euo pipefail

INSTALL_DIR=/opt/simplecloud
DATA_DIR=/var/lib/simplecloud
REPO=https://github.com/Amirabbasjadidi/Simple-Cloud.git
BRANCH=main
DOMAIN=""
PIP_INDEX=""
BACKUP_TIMER=0
BACKUP_KEEP=""
BACKUP_DIR=""
APT_UPGRADE=0
IMPORT_FROM=""
WORKERS=4
NETWORK_DRIVE=0
APP_USER=simplecloud
ENV_FILE=/etc/simplecloud.env
SERVICE_FILE=/etc/systemd/system/simplecloud.service
NGINX_SITE=/etc/nginx/sites-available/simplecloud

usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --dir) INSTALL_DIR="$2"; shift 2 ;;
        --data-dir) DATA_DIR="$2"; DATA_DIR_GIVEN=1; shift 2 ;;
        --repo) REPO="$2"; shift 2 ;;
        --branch) BRANCH="$2"; shift 2 ;;
        --domain) DOMAIN="$2"; DOMAIN_GIVEN=1; shift 2 ;;
        --pip-index) PIP_INDEX="$2"; shift 2 ;;
        --backup-timer) BACKUP_TIMER=1; shift ;;
        --backup-keep) BACKUP_KEEP="$2"; shift 2 ;;
        --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
        --upgrade) APT_UPGRADE=1; shift ;;
        --import-from) IMPORT_FROM="$2"; shift 2 ;;
        --workers) WORKERS="$2"; shift 2 ;;
        --network-drive) NETWORK_DRIVE=1; shift ;;
        -h|--help) usage 0 ;;
        *) echo "Unknown option: $1" >&2; usage 1 ;;
    esac
done

log() { printf '\n==> %s\n' "$*"; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

# Re-running without --data-dir/--domain keeps what the existing install uses, so an upgrade
# never points the service at an empty data directory or changes the Nginx server name.
if [ -z "${DATA_DIR_GIVEN:-}" ] && [ -f "$ENV_FILE" ] && grep -q '^DATABASE=' "$ENV_FILE"; then
    DATA_DIR=$(dirname "$(grep '^DATABASE=' "$ENV_FILE" | tail -n1 | cut -d= -f2-)")
    echo "Using the existing data directory $DATA_DIR (from $ENV_FILE)"
fi
if [ -z "${DOMAIN_GIVEN:-}" ] && [ -f "$NGINX_SITE" ]; then
    OLD_NAME=$(sed -n 's/^[[:space:]]*server_name[[:space:]]\{1,\}\([^;]*\);.*/\1/p' "$NGINX_SITE" | head -n1)
    if [ -n "$OLD_NAME" ] && [ "$OLD_NAME" != "_" ]; then DOMAIN="$OLD_NAME"; echo "Using the existing domain $DOMAIN"; fi
fi

if [ -f "$ENV_FILE" ] && grep -q '^DRIVE_SOCKET=.' "$ENV_FILE"; then NETWORK_DRIVE=1; fi
SMB_INCLUDE=/etc/samba/simplecloud-drive.conf

[ "$(id -u)" -eq 0 ] || die "run as root: sudo $0 $*"
if [ "$NETWORK_DRIVE" -eq 1 ] && [ -f /etc/samba/smb.conf ] && \
   grep -Eiq '^[[:space:]]*username map[[:space:]]*=' /etc/samba/smb.conf; then
    die "/etc/samba/smb.conf already sets 'username map', which the network drive needs. Remove it or install without --network-drive."
fi
[ -z "$BACKUP_KEEP" ] || [[ "$BACKUP_KEEP" =~ ^[1-9][0-9]*$ ]] || die "--backup-keep must be a positive number"
[ -z "$BACKUP_DIR" ] || [[ "$BACKUP_DIR" == /* ]] || die "--backup-dir must be an absolute path"
[[ "$WORKERS" =~ ^[0-9]+$ ]] || die "--workers must be a number"

# ---------------------------------------------------------------- packages
log "Installing packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update
if [ "$APT_UPGRADE" -eq 1 ]; then apt-get upgrade -y; fi
PKGS=(python3 python3-venv python3-pip git nginx openssl curl ffmpeg)  # ffmpeg: video thumbnails
[ "$NETWORK_DRIVE" -eq 0 ] || PKGS+=(samba fuse3)
apt-get install -y "${PKGS[@]}"

# ---------------------------------------------------------------- system user
if ! id "$APP_USER" >/dev/null 2>&1; then
    log "Creating system user $APP_USER"
    useradd --system --home-dir "$DATA_DIR" --no-create-home --shell /usr/sbin/nologin "$APP_USER"
fi

# ---------------------------------------------------------------- code
# Code lives in $INSTALL_DIR, owned by root and read-only for the service user.
if [ -d "$INSTALL_DIR/.git" ]; then
    log "Updating code in $INSTALL_DIR"
    git -C "$INSTALL_DIR" fetch --quiet origin "$BRANCH"
    git -C "$INSTALL_DIR" checkout --quiet "$BRANCH"
    git -C "$INSTALL_DIR" pull --quiet --ff-only origin "$BRANCH"
elif [ -e "$INSTALL_DIR" ] && [ -n "$(ls -A "$INSTALL_DIR" 2>/dev/null)" ]; then
    die "$INSTALL_DIR exists, is not empty and is not a git checkout. Choose another --dir."
else
    log "Cloning $REPO ($BRANCH) into $INSTALL_DIR"
    git clone --quiet --branch "$BRANCH" "$REPO" "$INSTALL_DIR"
fi

log "Python virtual environment"
[ -x "$INSTALL_DIR/venv/bin/python" ] || python3 -m venv "$INSTALL_DIR/venv"
PIP_ARGS=()
if [ -n "$PIP_INDEX" ]; then
    PIP_ARGS+=(--index-url "$PIP_INDEX")
    # A plain-HTTP mirror must be marked trusted or pip refuses it.
    case "$PIP_INDEX" in http://*) PIP_ARGS+=(--trusted-host "$(echo "$PIP_INDEX" | sed -E 's#^http://([^/:]+).*#\1#')") ;; esac
fi
"$INSTALL_DIR/venv/bin/pip" install --quiet "${PIP_ARGS[@]}" --upgrade pip
"$INSTALL_DIR/venv/bin/pip" install --quiet "${PIP_ARGS[@]}" -r "$INSTALL_DIR/requirements.txt"

# ---------------------------------------------------------------- data
install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$DATA_DIR" "$DATA_DIR/uploads" "$DATA_DIR/backups"
if [ -n "$IMPORT_FROM" ]; then
    [ -f "$IMPORT_FROM/database.db" ] || die "$IMPORT_FROM/database.db not found"
    if [ -e "$DATA_DIR/database.db" ]; then
        echo "Data dir already has a database.db; skipping import (nothing overwritten)."
    else
        log "Copying data from $IMPORT_FROM (the old copy is left in place)"
        cp -a "$IMPORT_FROM/database.db" "$DATA_DIR/"
        for f in database.db-wal database.db-shm; do
            [ ! -e "$IMPORT_FROM/$f" ] || cp -a "$IMPORT_FROM/$f" "$DATA_DIR/"
        done
        [ ! -d "$IMPORT_FROM/uploads" ] || cp -a "$IMPORT_FROM/uploads/." "$DATA_DIR/uploads/"
        chown -R "$APP_USER:$APP_USER" "$DATA_DIR"
    fi
fi

# ---------------------------------------------------------------- config (existing values are kept)
set_default() {  # add KEY=VALUE to the env file only if KEY is not there yet
    grep -q "^$1=" "$ENV_FILE" 2>/dev/null || echo "$1=$2" >> "$ENV_FILE"
}
set_value() {  # set KEY=VALUE, replacing an existing line (values chosen on the command line)
    if grep -q "^$1=" "$ENV_FILE"; then
        local tmp; tmp=$(mktemp)
        awk -v k="$1" -v v="$2" 'BEGIN{FS=OFS="="} $1==k{print k "=" v; next} {print}' "$ENV_FILE" > "$tmp"
        cat "$tmp" > "$ENV_FILE"; rm -f "$tmp"
    else
        echo "$1=$2" >> "$ENV_FILE"
    fi
}
env_value() { grep "^$1=" "$ENV_FILE" | tail -n1 | cut -d= -f2-; }
log "Configuration in $ENV_FILE"
touch "$ENV_FILE"
set_default SECRET_KEY "$(openssl rand -hex 32)"
set_default DATABASE "$DATA_DIR/database.db"
set_default UPLOAD_FOLDER "$DATA_DIR/uploads"
set_default BACKUP_FOLDER "$DATA_DIR/backups"
# Database backups (timer and `flask backup --db-only`). Kept in the env file so re-running the
# installer without the options never changes the location or retention by accident.
if [ -n "$BACKUP_DIR" ]; then set_value DB_BACKUP_FOLDER "$BACKUP_DIR"; else set_default DB_BACKUP_FOLDER "$DATA_DIR/backups"; fi
if [ -n "$BACKUP_KEEP" ]; then set_value BACKUP_KEEP "$BACKUP_KEEP"; else set_default BACKUP_KEEP 14; fi
set_default PROXY_COUNT 1
set_default COOKIE_SECURE 0
set_default MAX_CONTENT_LENGTH 2147483648
if [ "$NETWORK_DRIVE" -eq 1 ]; then
    set_value DRIVE_SOCKET /run/simplecloud-drive.sock
    set_value DRIVE_MOUNT "$DATA_DIR/drive"
fi
chown root:"$APP_USER" "$ENV_FILE"
chmod 640 "$ENV_FILE"

# ---------------------------------------------------------------- database backup folder
# Used by the nightly timer and by "Back up now" in the admin dashboard, which runs inside the
# main service: both units get write access to it (ProtectSystem=strict makes the rest read-only).
DB_BACKUP_DIR=$(env_value DB_BACKUP_FOLDER)
KEEP=$(env_value BACKUP_KEEP)
mkdir -p "$DB_BACKUP_DIR"
# On a NAS share ownership comes from the mount options, so a failed chown is not fatal.
chown "$APP_USER:$APP_USER" "$DB_BACKUP_DIR" 2>/dev/null && chmod 750 "$DB_BACKUP_DIR" || true
if ! runuser -u "$APP_USER" -- test -w "$DB_BACKUP_DIR"; then
    MSG="$DB_BACKUP_DIR is not writable by the $APP_USER user (for a CIFS/NFS share, mount it with uid=$APP_USER or matching permissions)"
    [ "$BACKUP_TIMER" -eq 1 ] && die "$MSG"
    echo "Warning: $MSG. Database backups will fail until this is fixed; the admin dashboard shows it too."
fi

# ---------------------------------------------------------------- database (creates or migrates, backs up first)
log "Database setup / migration"
cd "$INSTALL_DIR"
FRESH=0
[ -s "$(env_value DATABASE)" ] || FRESH=1  # no database yet: migrate creates it and prints the admin password
runuser -u "$APP_USER" -- env SIMPLECLOUD_ENV_FILE="$ENV_FILE" "$INSTALL_DIR/venv/bin/flask" --app app migrate

# ---------------------------------------------------------------- systemd
log "systemd service"
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Simple Cloud
After=network.target

[Service]
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$ENV_FILE
# gthread: a long response (a big folder ZIP) is not killed by --timeout, which only catches a hung worker
ExecStart=$INSTALL_DIR/venv/bin/gunicorn --workers $WORKERS --worker-class gthread --threads 4 --bind 127.0.0.1:8000 --timeout 600 app:app
Restart=always
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$DATA_DIR -$DB_BACKUP_DIR

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --quiet simplecloud
systemctl restart simplecloud

# ---------------------------------------------------------------- network drive (optional)
# Samba serves \\server\<user>; the files come from a FUSE view of the database (drive_fuse.py,
# run as the app user), and Samba accounts/passwords are managed by a root helper the app reaches
# over a socket (drive_helper.py; the app itself keeps NoNewPrivileges).
if [ "$NETWORK_DRIVE" -eq 1 ]; then
    log "Network drive (SMB)"
    DRIVE_MOUNT=$(env_value DRIVE_MOUNT)
    install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$DRIVE_MOUNT"
    grep -q '^user_allow_other' /etc/fuse.conf 2>/dev/null || echo user_allow_other >> /etc/fuse.conf
    # Ubuntu's AppArmor profile for fusermount3 only allows mounts under home, /mnt, /media...
    # ("fusermount3: mount failed: Permission denied"); allow our mount point too.
    if [ -f /etc/apparmor.d/fusermount3 ]; then
        AA_LOCAL=/etc/apparmor.d/local/fusermount3
        mkdir -p /etc/apparmor.d/local
        grep -qF "$DRIVE_MOUNT/," "$AA_LOCAL" 2>/dev/null || cat >> "$AA_LOCAL" <<EOF
# Simple Cloud network drive (added by install.sh)
mount fstype={fuse,fuse.*} -> $DRIVE_MOUNT/,
umount $DRIVE_MOUNT/,
EOF
        if command -v apparmor_parser >/dev/null; then
            apparmor_parser -r /etc/apparmor.d/fusermount3 \
                || echo "Warning: could not reload the fusermount3 AppArmor profile; the network drive may not mount." >&2
        fi
    fi
    # No sandboxing options here: they give the service its own mount namespace, and smbd must see the mount.
    cat > /etc/systemd/system/simplecloud-drive.service <<EOF
[Unit]
Description=Simple Cloud network drive (file view for Samba)
After=network.target
Before=smbd.service

[Service]
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$ENV_FILE
ExecStartPre=-/usr/bin/fusermount3 -uz $DRIVE_MOUNT
ExecStart=$INSTALL_DIR/venv/bin/python -m simplecloud.drive_fuse
ExecStopPost=-/usr/bin/fusermount3 -uz $DRIVE_MOUNT
Restart=always

[Install]
WantedBy=multi-user.target
EOF
    cat > /etc/systemd/system/simplecloud-drive-helper.socket <<EOF
[Unit]
Description=Simple Cloud network drive helper (Samba accounts)

[Socket]
ListenStream=$(env_value DRIVE_SOCKET)
SocketUser=root
SocketGroup=$APP_USER
SocketMode=0660
Accept=yes

[Install]
WantedBy=sockets.target
EOF
    cat > /etc/systemd/system/simplecloud-drive-helper@.service <<EOF
[Unit]
Description=Simple Cloud network drive helper (Samba accounts)

[Service]
Environment=SIMPLECLOUD_ENV_FILE=$ENV_FILE
ExecStart=/usr/bin/python3 -I $INSTALL_DIR/simplecloud/drive_helper.py
StandardInput=socket
StandardOutput=socket
StandardError=journal
EOF
    grep -qx "include = $SMB_INCLUDE" /etc/samba/smb.conf || printf '\ninclude = %s\n' "$SMB_INCLUDE" >> /etc/samba/smb.conf
    systemctl daemon-reload
    systemctl enable --quiet simplecloud-drive.service simplecloud-drive-helper.socket smbd
    systemctl restart simplecloud-drive.service
    systemctl start simplecloud-drive-helper.socket
    SIMPLECLOUD_ENV_FILE="$ENV_FILE" python3 -I "$INSTALL_DIR/simplecloud/drive_helper.py" sync >/dev/null
    systemctl restart smbd
    if command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; then ufw allow Samba >/dev/null; fi
    echo "Users set their network drive password on the Settings page; the admin chooses who has it on the admin page."
fi

# ---------------------------------------------------------------- nginx
log "Nginx reverse proxy"
MAX_BODY=$(grep '^MAX_CONTENT_LENGTH=' "$ENV_FILE" | cut -d= -f2)
if [ -n "$DOMAIN" ]; then LISTEN="listen 80;"; NAME="$DOMAIN"; else LISTEN="listen 80 default_server;"; NAME="_"; fi
# Nginx sends the files itself (the app answers with X-Accel-Redirect after checking access), so a
# long film or a paused player never ties up an app worker or hits its timeout. Nginx reads the
# uploads through the app's group; the CSP of each internal location comes from the app's code.
UPLOADS=$(env_value UPLOAD_FOLDER); UPLOADS=${UPLOADS%/}
NGINX_USER=$(awk '$1 == "user" { sub(";", "", $2); print $2; exit }' /etc/nginx/nginx.conf 2>/dev/null || true)
NGINX_USER=${NGINX_USER:-www-data}
usermod -aG "$APP_USER" "$NGINX_USER"
file_csp() { (cd "$INSTALL_DIR" && venv/bin/python -B -c "from simplecloud.files import FILE_CSP; print(FILE_CSP['$1'])"); }
CSP_SANDBOX=$(file_csp sandbox); CSP_PDF=$(file_csp pdf)
if [ -f "$NGINX_SITE" ] && ! grep -q "Generated by Simple Cloud install.sh" "$NGINX_SITE"; then
    # Hand-edited (e.g. TLS added later): never overwrite. Delete the file to regenerate it.
    echo "$NGINX_SITE was edited by hand; leaving it unchanged."
    grep -q "location /_files/" "$NGINX_SITE" || echo "To let Nginx send files (smooth video streaming, no 10-minute cut), add the two 'location /_files/...' blocks of a generated config to it and run the installer again."
else
cat > "$NGINX_SITE" <<EOF
# Generated by Simple Cloud install.sh (plain HTTP). Edit freely; the installer then stops rewriting it.
server {
    $LISTEN
    server_name $NAME;

    client_max_body_size $(( MAX_BODY / 1048576 + 16 ))m;
    proxy_request_buffering off;
    proxy_read_timeout 600s;
    proxy_send_timeout 600s;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header X-Forwarded-Host \$host;
    }

    # Files, sent by Nginx after the app checked access (X-Accel-Redirect); never reachable directly.
    location /_files/sandbox/ {
        internal;
        alias $UPLOADS/;
        send_timeout 1h;  # a paused video player may not read for a long time
        add_header Content-Security-Policy "$CSP_SANDBOX" always;
        add_header X-Content-Type-Options nosniff always;
        add_header Referrer-Policy same-origin always;
        add_header X-Frame-Options SAMEORIGIN always;
    }
    location /_files/pdf/ {
        internal;
        alias $UPLOADS/;
        send_timeout 1h;
        add_header Content-Security-Policy "$CSP_PDF" always;
        add_header X-Content-Type-Options nosniff always;
        add_header Referrer-Policy same-origin always;
        add_header X-Frame-Options SAMEORIGIN always;
    }
}
EOF
fi
# Turned on only when the config has the locations and Nginx can read the uploads (on some NAS
# mounts it can't); otherwise the app keeps sending files itself.
ACCEL=""
# (ls rather than "test -r X -a -x X", which failed on a server where www-data could read the folder.)
if grep -q "location /_files/" "$NGINX_SITE" && runuser -u "$NGINX_USER" -- ls "$UPLOADS" >/dev/null 2>&1; then
    ACCEL=/_files/
else
    echo "Nginx can't serve the files directly; the app sends them (videos may stall, downloads stop after 10 minutes)."
fi
RESTART_APP=0
if [ "$(env_value X_ACCEL_PREFIX || true)" != "$ACCEL" ]; then set_value X_ACCEL_PREFIX "$ACCEL"; RESTART_APP=1; fi
ln -sf "$NGINX_SITE" /etc/nginx/sites-enabled/simplecloud
if [ -z "$DOMAIN" ] && [ -L /etc/nginx/sites-enabled/default ]; then
    # Both would claim default_server. Only the symlink is removed; sites-available/default stays.
    echo "Disabling the stock 'default' Nginx site (re-enable: ln -s ../sites-available/default /etc/nginx/sites-enabled/)"
    rm /etc/nginx/sites-enabled/default
fi
nginx -t
systemctl restart nginx  # restart, not reload: its workers pick up the new group
[ "$RESTART_APP" -eq 0 ] || systemctl restart simplecloud

# ---------------------------------------------------------------- daily database backup (optional)
# Only the database: uploads are too large to copy every night. A full backup with the uploads
# is a manual command (`flask backup`), never run by the timer.
BACKUP_UNIT=/etc/systemd/system/simplecloud-backup.service
if [ "$BACKUP_TIMER" -eq 1 ] || [ -f "$BACKUP_UNIT" ]; then
    log "Daily database backup: keeps $KEEP archives in $DB_BACKUP_DIR"
    cat > "$BACKUP_UNIT" <<EOF
[Unit]
Description=Simple Cloud database backup
RequiresMountsFor=$DB_BACKUP_DIR

[Service]
Type=oneshot
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$ENV_FILE
Environment=SIMPLECLOUD_ENV_FILE=$ENV_FILE
ExecStart=$INSTALL_DIR/venv/bin/flask --app app backup --db-only --keep $KEEP
Nice=10
IOSchedulingClass=idle
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$DATA_DIR $DB_BACKUP_DIR
EOF
    cat > /etc/systemd/system/simplecloud-backup.timer <<EOF
[Unit]
Description=Daily Simple Cloud database backup

[Timer]
OnCalendar=*-*-* 03:00:00
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload
    # Re-runs refresh the unit but leave a timer you disabled disabled.
    [ "$BACKUP_TIMER" -eq 0 ] || systemctl enable --now --quiet simplecloud-backup.timer
fi

# ---------------------------------------------------------------- done
log "Status"
systemctl --no-pager --lines=0 status simplecloud || true
sleep 2
URL="http://${DOMAIN:-$(hostname -I | awk '{print $1}')}"
if curl -fsS -o /dev/null "http://127.0.0.1:8000/login"; then
    echo "Simple Cloud is running at $URL"
else
    echo "The service did not answer yet. Check: journalctl -u simplecloud -n 50"
fi
if [ "$FRESH" -eq 1 ]; then
    echo "Fresh install: the initial admin password was printed above (search for 'Initial admin')."
    echo "Missed it? Set a new one (asked for twice, hidden):"
    echo "  cd $INSTALL_DIR && sudo -u $APP_USER SIMPLECLOUD_ENV_FILE=$ENV_FILE venv/bin/flask --app app changepassword --username admin --force-change"
fi
