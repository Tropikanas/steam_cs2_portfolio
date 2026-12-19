#!/usr/bin/env bash
# Production deploy for Steamfolio. Installed as /usr/local/sbin/steamfolio-deploy.
# Invoked only through the restricted steamfolio-deploy SSH account.
set -Eeuo pipefail

APP_DIR="/opt/steamfolio/app"
VENV="/opt/steamfolio/venv"
BACKUP_DIR="/var/lib/steamfolio/backups"
BRANCH="main"
EXPECTED_REMOTE="git@github-steamfolio:Tropikanas/steam_cs2_portfolio.git"
UPDATED=0
MAINTENANCE=0
BACKUP_GZ=""
OLD_SHA=""
ACTIVE_TIMERS=()

log() { printf '[steamfolio-deploy] %s\n' "$*"; }
die() { log "ERROR: $*"; exit 1; }

[[ "$EUID" -eq 0 ]] || die "must run as root"
[[ -d "$APP_DIR/.git" ]] || die "Git checkout not found: $APP_DIR"
[[ -x "$VENV/bin/python" ]] || die "Python environment not found: $VENV"
[[ -f /etc/steamfolio/steamfolio.env ]] || die "application environment file is missing"
command -v git >/dev/null || die "git is missing"
command -v flock >/dev/null || die "flock is missing"
command -v gzip >/dev/null || die "gzip is missing"
command -v runuser >/dev/null || die "runuser is missing"

# Read the existing app configuration to locate the live SQLite database.
set -a
# shellcheck disable=SC1091
. /etc/steamfolio/steamfolio.env
set +a
DB="${STEAMFOLIO_DB:-/var/lib/steamfolio/steamfolio.db}"
case "$DB" in
    /var/lib/steamfolio/*) ;;
    *) die "database path is outside /var/lib/steamfolio: $DB" ;;
esac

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

restore_database() {
    [[ -s "$BACKUP_GZ" ]] || { log "No database backup available for restore"; return 1; }
    local restore_file="${DB}.deploy-restore"
    rm -f "$restore_file" "${DB}-wal" "${DB}-shm"
    gzip -dc "$BACKUP_GZ" > "$restore_file"
    "$VENV/bin/python" - "$restore_file" <<'PY'
import sqlite3
import sys
con = sqlite3.connect(sys.argv[1])
try:
    result = con.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise SystemExit(f"restored database integrity check failed: {result}")
finally:
    con.close()
PY
    chown steamfolio:steamfolio "$restore_file"
    chmod 600 "$restore_file"
    mv -f "$restore_file" "$DB"
    rm -f "${DB}-wal" "${DB}-shm"
    log "Database restored from $BACKUP_GZ"
}

restart_previous_timers() {
    local unit
    for unit in "${ACTIVE_TIMERS[@]}"; do
        systemctl start "$unit" || log "WARNING: could not restart $unit"
    done
}

rollback_on_failure() {
    local result=$?
    if [[ "$result" -ne 0 ]]; then
        trap - EXIT
        log "Deployment failed; attempting to restore the previous working state."

        if [[ "$UPDATED" -eq 1 ]]; then
            systemctl stop steamfolio-web || true
            systemctl stop steamfolio-collect.service steamfolio-backup.service steamfolio-health.service || true

            if [[ -n "$BACKUP_GZ" && -s "$BACKUP_GZ" ]]; then
                restore_database || log "CRITICAL: database restore failed"
            fi

            cd "$APP_DIR"
            if git reset --hard "$OLD_SHA"; then
                rm -rf "$APP_DIR/build" "$APP_DIR"/*.egg-info
                if "$VENV/bin/python" -m pip install --disable-pip-version-check --no-input --upgrade --force-reinstall "$APP_DIR" \
                    && /usr/local/bin/steamfolio runs -n 1 >/dev/null \
                    && systemctl start steamfolio-web \
                    && wait_for_local_site; then
                    log "Previous application version restored successfully."
                else
                    log "CRITICAL: application rollback or health check failed. Inspect steamfolio-web logs."
                fi
            else
                log "CRITICAL: could not reset the source checkout to $OLD_SHA"
            fi
        elif [[ "$MAINTENANCE" -eq 1 ]]; then
            systemctl start steamfolio-web || true
        fi

        restart_previous_timers
    fi
    exit "$result"
}
trap rollback_on_failure EXIT

# Pause scheduled jobs so none can write to SQLite during migration or rollback.
for unit in steamfolio-collect.timer steamfolio-backup.timer steamfolio-health.timer; do
    if systemctl is-active --quiet "$unit"; then
        ACTIVE_TIMERS+=("$unit")
        systemctl stop "$unit"
    fi
done

# Let any already-running one-shot task finish before taking the database snapshot.
for unit in steamfolio-collect.service steamfolio-backup.service steamfolio-health.service; do
    for attempt in $(seq 1 90); do
        systemctl is-active --quiet "$unit" || break
        sleep 2
    done
    systemctl is-active --quiet "$unit" && die "$unit did not finish in time"
done

systemctl stop steamfolio-web
MAINTENANCE=1

[[ -s "$DB" ]] || die "database is missing or empty: $DB"
install -d -o steamfolio -g steamfolio -m 700 "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_FILE="$BACKUP_DIR/predeploy-$STAMP.db"
BACKUP_GZ="$BACKUP_FILE.gz"
log "Creating a consistent SQLite backup: $BACKUP_GZ"

"$VENV/bin/python" - "$DB" "$BACKUP_FILE" <<'PY'
import sqlite3
import sys
source = sqlite3.connect(sys.argv[1], timeout=30)
destination = sqlite3.connect(sys.argv[2])
try:
    source.backup(destination)
    destination.commit()
    result = destination.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise SystemExit(f"database backup integrity check failed: {result}")
finally:
    destination.close()
    source.close()
PY

[[ -s "$BACKUP_FILE" ]] || die "database backup was not created"
gzip -n "$BACKUP_FILE"
chown steamfolio:steamfolio "$BACKUP_GZ"
chmod 600 "$BACKUP_GZ"
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'predeploy-*.db.gz' -mtime +30 -delete

UPDATED=1
log "Updating checkout to $TARGET_SHA"
git reset --hard "$TARGET_SHA"

rm -rf "$APP_DIR/build" "$APP_DIR"/*.egg-info
log "Installing application into virtual environment"
"$VENV/bin/python" -m pip install --disable-pip-version-check --no-input --upgrade --force-reinstall "$APP_DIR"

# Run schema migrations and a database read before bringing the web process back.
log "Checking database migrations"
/usr/local/bin/steamfolio runs -n 1 >/dev/null

log "Starting web service"
systemctl start steamfolio-web
wait_for_local_site || die "local HTTP health check failed after restart"
systemctl is-active --quiet steamfolio-web || die "steamfolio-web is not active"

restart_previous_timers
MAINTENANCE=0
UPDATED=0
log "SUCCESS: $OLD_SHA -> $TARGET_SHA"
log "Database backup: $BACKUP_GZ"
