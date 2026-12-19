#!/usr/bin/env bash
# Production deploy for Steamfolio. Installed as /usr/local/sbin/steamfolio-deploy.
# Invoked only through the restricted steamfolio-deploy SSH account.
set -Eeuo pipefail

APP_DIR="/opt/steamfolio/app"
VENV="/opt/steamfolio/venv"
DB="/var/lib/steamfolio/steamfolio.db"
BACKUP_DIR="/var/lib/steamfolio/backups"
BRANCH="main"
EXPECTED_REMOTE="git@github-steamfolio:Tropikanas/steam_cs2_portfolio.git"
UPDATED=0
OLD_SHA=""

log() { printf '[steamfolio-deploy] %s\n' "$*"; }
die() { log "ERROR: $*"; exit 1; }

[[ "$EUID" -eq 0 ]] || die "must run as root"
[[ -d "$APP_DIR/.git" ]] || die "Git checkout not found: $APP_DIR"
[[ -x "$VENV/bin/python" ]] || die "Python environment not found: $VENV"
command -v git >/dev/null || die "git is missing"
command -v flock >/dev/null || die "flock is missing"
command -v gzip >/dev/null || die "gzip is missing"

exec 9>/run/lock/steamfolio-deploy.lock
flock -n 9 || die "another deployment is already running"

cd "$APP_DIR"
[[ "$(git remote get-url origin)" == "$EXPECTED_REMOTE" ]] || die "unexpected origin remote"
[[ "$(git branch --show-current)" == "$BRANCH" ]] || die "checkout is not on $BRANCH"
[[ -z "$(git status --porcelain)" ]] || die "working tree is not clean; refusing to overwrite local changes"

OLD_SHA="$(git rev-parse HEAD)"
log "Current version: $OLD_SHA"

git fetch --prune origin "$BRANCH"
TARGET_SHA="$(git rev-parse "origin/$BRANCH")"
[[ "$TARGET_SHA" =~ ^[0-9a-f]{40}$ ]] || die "could not resolve target commit"
if [[ "$TARGET_SHA" == "$OLD_SHA" ]]; then
    log "Already up to date."
    exit 0
fi

# Snapshot SQLite consistently, including committed WAL content, before changing application code.
[[ -s "$DB" ]] || die "database is missing or empty: $DB"
install -d -o steamfolio -g steamfolio -m 700 "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_FILE="$BACKUP_DIR/predeploy-$STAMP.db"
BACKUP_GZ="$BACKUP_FILE.gz"
log "Creating database backup: $BACKUP_GZ"

"$VENV/bin/python" - "$DB" "$BACKUP_FILE" <<'PY'
import sqlite3
import sys

source_path, backup_path = sys.argv[1:3]
source = sqlite3.connect(source_path, timeout=30)
destination = sqlite3.connect(backup_path)
try:
    source.backup(destination)
    destination.commit()
finally:
    destination.close()
    source.close()
PY

[[ -s "$BACKUP_FILE" ]] || die "database backup was not created"
gzip -n "$BACKUP_FILE"
chown steamfolio:steamfolio "$BACKUP_GZ"
chmod 600 "$BACKUP_GZ"
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'predeploy-*.db.gz' -mtime +30 -delete

wait_for_local_site() {
    local attempt
    for attempt in $(seq 1 30); do
        if "$VENV/bin/python" - <<'PY'
import sys
import urllib.request

try:
    with urllib.request.urlopen("http://127.0.0.1:8000/login", timeout=4) as response:
        sys.exit(0 if response.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
        then
            return 0
        fi
        sleep 2
    done
    return 1
}

rollback_on_failure() {
    local result=$?
    if [[ "$result" -ne 0 && "$UPDATED" -eq 1 ]]; then
        trap - EXIT
        log "Deployment failed; restoring application code to $OLD_SHA"
        cd "$APP_DIR"
        if git reset --hard "$OLD_SHA" \
            && { rm -rf "$APP_DIR/build" "$APP_DIR"/*.egg-info; true; } \
            && "$VENV/bin/python" -m pip install --disable-pip-version-check --no-input --upgrade --force-reinstall "$APP_DIR" \
            && systemctl restart steamfolio-web \
            && wait_for_local_site; then
            log "Application code rolled back successfully. Database backup remains at $BACKUP_GZ"
        else
            log "CRITICAL: automatic code rollback or health check failed. Inspect steamfolio-web logs."
        fi
    fi
    exit "$result"
}
trap rollback_on_failure EXIT

UPDATED=1
log "Updating checkout to $TARGET_SHA"
git reset --hard "$TARGET_SHA"

rm -rf "$APP_DIR/build" "$APP_DIR"/*.egg-info
log "Installing application into virtual environment"
"$VENV/bin/python" -m pip install --disable-pip-version-check --no-input --upgrade --force-reinstall "$APP_DIR"

log "Restarting web service"
systemctl restart steamfolio-web
wait_for_local_site || die "local HTTP health check failed after restart"
systemctl is-active --quiet steamfolio-web || die "steamfolio-web is not active"

# Keep the installed deploy helper in sync for the next run. Replace atomically.
if [[ -f "$APP_DIR/deploy/steamfolio-deploy.sh" ]]; then
    install -o root -g root -m 755 "$APP_DIR/deploy/steamfolio-deploy.sh" /usr/local/sbin/steamfolio-deploy.next
    mv -f /usr/local/sbin/steamfolio-deploy.next /usr/local/sbin/steamfolio-deploy
fi

UPDATED=0
log "SUCCESS: $OLD_SHA -> $TARGET_SHA"
log "Database backup: $BACKUP_GZ"
