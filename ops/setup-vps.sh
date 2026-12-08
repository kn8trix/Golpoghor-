#!/usr/bin/env bash
# Provision Golpoghor on a fresh Oracle Cloud Ubuntu instance.
# Usage:  sudo DOMAIN=watch.example.com bash ops/setup-vps.sh
# Safe to re-run: it re-installs deps and restarts the service.
set -euo pipefail

APP_USER="golpoghor"
APP_DIR="/opt/golpoghor"
REPO="https://github.com/kn8trix/Golpoghor-.git"
DOMAIN="${DOMAIN:-}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this with sudo." >&2
  exit 1
fi

echo "==> Installing system packages"
apt-get update
apt-get install -y python3 python3-venv python3-pip ffmpeg nginx git curl

echo "==> Creating service user"
id -u "$APP_USER" >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin "$APP_USER"

echo "==> Fetching code into $APP_DIR"
mkdir -p "$APP_DIR"
if [ ! -d "$APP_DIR/.git" ]; then
  git clone "$REPO" "$APP_DIR"
else
  git -C "$APP_DIR" fetch origin main
  git -C "$APP_DIR" reset --hard origin/main
fi
chown -R "$APP_USER":"$APP_USER" "$APP_DIR"

echo "==> Python environment"
[ -d "$APP_DIR/.venv" ] || sudo -u "$APP_USER" python3 -m venv "$APP_DIR/.venv"
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

echo "==> Environment file"
if [ ! -f "$APP_DIR/.env" ]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  # Generate a strong session secret up front.
  sed -i "s|^SESSION_SECRET=.*|SESSION_SECRET=$(openssl rand -hex 32)|" "$APP_DIR/.env"
  if [ -n "$DOMAIN" ]; then
    sed -i "s|^BASE_URL=.*|BASE_URL=https://$DOMAIN|" "$APP_DIR/.env"
  fi
  echo "!! Created $APP_DIR/.env — add GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET before going live."
fi
chown "$APP_USER":"$APP_USER" "$APP_DIR/.env"
chmod 600 "$APP_DIR/.env"

echo "==> Upload directory"
mkdir -p "$APP_DIR/media"
chown -R "$APP_USER":"$APP_USER" "$APP_DIR/media"

echo "==> systemd service"
cp "$APP_DIR/ops/golpoghor.service" /etc/systemd/system/golpoghor.service
systemctl daemon-reload
systemctl enable --now golpoghor
systemctl restart golpoghor

if [ -n "$DOMAIN" ]; then
  echo "==> nginx vhost for $DOMAIN"
  sed "s/example.com/$DOMAIN/g" "$APP_DIR/ops/nginx-golpoghor.conf" > /etc/nginx/sites-available/golpoghor
  ln -sf /etc/nginx/sites-available/golpoghor /etc/nginx/sites-enabled/golpoghor
  rm -f /etc/nginx/sites-enabled/default
  nginx -t
  systemctl reload nginx
fi

sleep 2
echo "==> Service status"
systemctl --no-pager --lines=5 status golpoghor || true
echo "==> Local health check"
curl -s -o /dev/null -w "GET / -> %{http_code}\n" http://127.0.0.1:8000/ || true
echo
echo "Next: open ports 80/443 in the OCI Security List AND the instance firewall,"
echo "then run: certbot --nginx -d $DOMAIN"
