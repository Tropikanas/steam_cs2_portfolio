#!/usr/bin/env bash
# One-time root setup for a restricted GitHub Actions deploy account.
set -Eeuo pipefail

APP_DIR="/opt/steamfolio/app"
DEPLOY_USER="steamfolio-deploy"
DEPLOY_HOME="/home/steamfolio-deploy"
DEPLOY_SCRIPT="/usr/local/sbin/steamfolio-deploy"
SUDOERS_FILE="/etc/sudoers.d/steamfolio-deploy"

[[ "$EUID" -eq 0 ]] || { echo "Run this script as root." >&2; exit 1; }
[[ -d "$APP_DIR/.git" ]] || { echo "Git checkout not found: $APP_DIR" >&2; exit 1; }
[[ -f "$APP_DIR/deploy/steamfolio-deploy.sh" ]] || { echo "Deploy script is missing. Update the checkout first." >&2; exit 1; }
command -v visudo >/dev/null || { echo "visudo is required (sudo package)." >&2; exit 1; }

echo "Paste the GitHub Actions public SSH key (one line, starts with ssh-ed25519):"
IFS= read -r PUBLIC_KEY
[[ "$PUBLIC_KEY" =~ ^ssh-ed25519[[:space:]]+[A-Za-z0-9+/]+={0,3}([[:space:]].*)?$ ]] || {
    echo "Invalid public key. Expected an ssh-ed25519 public key." >&2
    exit 1
}

TEMP_KEY="$(mktemp)"
trap 'rm -f "$TEMP_KEY"' EXIT
printf '%s\n' "$PUBLIC_KEY" > "$TEMP_KEY"
ssh-keygen -l -f "$TEMP_KEY" >/dev/null || { echo "Public key could not be parsed." >&2; exit 1; }

if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
    useradd --create-home --home-dir "$DEPLOY_HOME" --shell /bin/bash "$DEPLOY_USER"
fi
passwd -l "$DEPLOY_USER" >/dev/null 2>&1 || true
install -d -o "$DEPLOY_USER" -g "$DEPLOY_USER" -m 700 "$DEPLOY_HOME/.ssh"
AUTH_KEYS="$DEPLOY_HOME/.ssh/authorized_keys"
touch "$AUTH_KEYS"
chown "$DEPLOY_USER:$DEPLOY_USER" "$AUTH_KEYS"
chmod 600 "$AUTH_KEYS"

if ! grep -Fq "$PUBLIC_KEY" "$AUTH_KEYS"; then
    printf 'restrict,command="/usr/bin/sudo -n %s" %s\n' "$DEPLOY_SCRIPT" "$PUBLIC_KEY" >> "$AUTH_KEYS"
fi

cat > "$SUDOERS_FILE" <<EOF
$DEPLOY_USER ALL=(root) NOPASSWD: $DEPLOY_SCRIPT
EOF
chown root:root "$SUDOERS_FILE"
chmod 440 "$SUDOERS_FILE"
visudo -cf "$SUDOERS_FILE"

# The checkout stays root-owned; the deploy account receives no write access to application files.
chown -R root:root "$APP_DIR"
find "$APP_DIR" -type d -exec chmod 755 {} +
find "$APP_DIR" -type f -exec chmod 644 {} +

install -o root -g root -m 755 "$APP_DIR/deploy/steamfolio-deploy.sh" "$DEPLOY_SCRIPT"
chmod 755 /usr/local/sbin
chown root:root "$DEPLOY_SCRIPT"

echo
echo "Setup completed."
echo "Deploy user: $DEPLOY_USER"
echo "SSH key is restricted to triggering the deploy script; no shell, forwarding, or PTY."
echo "Allowed sudo command: $DEPLOY_SCRIPT"
echo "No application service was restarted and no database was changed."
