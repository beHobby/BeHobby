#!/usr/bin/env bash
# Install or update BeHobby on a fresh Ubuntu 24.04 server. Run as root:
#
#   curl -fsSL https://raw.githubusercontent.com/beHobby/BeHobby/main/deploy/install.sh | bash -s -- app.behobby.com you@example.com
#
# Arguments: the domain (its DNS A record must already point to this server; on Cloudflare
# keep it "DNS only" at least for the first install, and use SSL mode "Full (strict)" if the
# proxy is switched on later, never "Flexible") and an email
# address for the free Let's Encrypt certificate (expiry notices only).
# Running it again updates the code, applies database changes and restarts. It never
# overwrites /etc/behobby/behobby.env, where the secrets and API keys live.
set -euo pipefail

DOMAIN="${1:?Usage: install.sh <domain> <email for the certificate>}"
EMAIL="${2:?Usage: install.sh <domain> <email for the certificate>}"
REPO="https://github.com/beHobby/BeHobby.git"
APP_DIR=/opt/behobby
ENV_FILE=/etc/behobby/behobby.env

[ "$(id -u)" -eq 0 ] || { echo "Please run as root."; exit 1; }
step() { echo; echo "==> $*"; }

step "System packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q git python3-venv python3-dev build-essential postgresql nginx certbot python3-certbot-nginx \
  ufw unattended-upgrades
dpkg-reconfigure -f noninteractive unattended-upgrades

step "Firewall: only SSH and web"
ufw allow OpenSSH >/dev/null
ufw allow "Nginx Full" >/dev/null
ufw --force enable >/dev/null

step "Service user and code"
id behobby &>/dev/null || useradd --system --create-home --home-dir /home/behobby --shell /usr/sbin/nologin behobby
# git runs as the owner of the folder: run as root, it refuses ("dubious ownership").
if [ -d "$APP_DIR/.git" ]; then
  chown -R behobby:behobby "$APP_DIR"
  sudo -u behobby git -C "$APP_DIR" fetch -q origin main
  sudo -u behobby git -C "$APP_DIR" reset -q --hard FETCH_HEAD
else
  git clone -q "$REPO" "$APP_DIR"
  chown -R behobby:behobby "$APP_DIR"
fi
echo "Code version: $(sudo -u behobby git -C "$APP_DIR" log -1 --format='%h %s')"
sudo -u behobby python3 -m venv "$APP_DIR/.venv"
sudo -u behobby "$APP_DIR/.venv/bin/pip" install -q --upgrade pip
sudo -u behobby "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

step "Settings file"
mkdir -p /etc/behobby
if [ ! -f "$ENV_FILE" ]; then
  DB_PASSWORD="$(openssl rand -hex 24)"
  cat > "$ENV_FILE" <<ENV
# BeHobby settings. Edit with: nano $ENV_FILE   then: systemctl restart behobby
DJANGO_SECRET_KEY=$(openssl rand -hex 32)
DJANGO_DEBUG=false
DJANGO_ALLOWED_HOSTS=$DOMAIN
POSTGRES_DB=behobby
POSTGRES_USER=behobby
POSTGRES_PASSWORD=$DB_PASSWORD
POSTGRES_HOST=localhost
POSTGRES_PORT=5432

# Channel API keys: fill in, then restart. Leave empty until you have them.
CHANNEL_BRICKLINK_CONSUMER_KEY=
CHANNEL_BRICKLINK_CONSUMER_SECRET=
CHANNEL_BRICKLINK_TOKEN_VALUE=
CHANNEL_BRICKLINK_TOKEN_SECRET=
CHANNEL_BRICKOWL_API_KEY=
CHANNEL_WOOCOMMERCE_CONSUMER_KEY=
CHANNEL_WOOCOMMERCE_CONSUMER_SECRET=
ENV
fi
chown root:behobby "$ENV_FILE"
chmod 640 "$ENV_FILE"
set -a; . "$ENV_FILE"; set +a

step "Database"
sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='$POSTGRES_USER'" | grep -q 1 \
  || sudo -u postgres psql -qc "CREATE ROLE $POSTGRES_USER LOGIN PASSWORD '$POSTGRES_PASSWORD'"
sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='$POSTGRES_DB'" | grep -q 1 \
  || sudo -u postgres createdb -O "$POSTGRES_USER" "$POSTGRES_DB"

manage() { sudo -u behobby --preserve-env "$APP_DIR/.venv/bin/python" "$APP_DIR/manage.py" "$@"; }
manage migrate --noinput
manage collectstatic --noinput -v0
manage setup_channels

step "Command shortcut: behobby <command>"
cat > /usr/local/bin/behobby <<'CMD'
#!/usr/bin/env bash
# Run a BeHobby management command as the service user, e.g.: behobby shadow_compare BrickLink
exec sudo -u behobby bash -c 'set -a; . /etc/behobby/behobby.env; set +a; cd /opt/behobby && exec .venv/bin/python manage.py "$@"' _ "$@"
CMD
chmod 755 /usr/local/bin/behobby

step "Daily database backup (kept 14 days)"
mkdir -p /var/backups/behobby && chown postgres:postgres /var/backups/behobby
cat > /etc/cron.d/behobby-backup <<CRON
30 3 * * * postgres pg_dump -Fc $POSTGRES_DB > /var/backups/behobby/behobby-\$(date +\%F).dump && find /var/backups/behobby -name '*.dump' -mtime +14 -delete
CRON

step "App service and scheduled jobs"
cp "$APP_DIR"/deploy/systemd/*.service "$APP_DIR"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable -q --now behobby.service
systemctl restart behobby.service
for t in "$APP_DIR"/deploy/systemd/*.timer; do systemctl enable -q --now "$(basename "$t")"; done

step "Web server and certificate"
sed "s/__DOMAIN__/$DOMAIN/g" "$APP_DIR/deploy/nginx.conf" > /etc/nginx/sites-available/behobby
ln -sf /etc/nginx/sites-available/behobby /etc/nginx/sites-enabled/behobby
rm -f /etc/nginx/sites-enabled/default
nginx -t -q && systemctl reload nginx
# The site file above is plain HTTP, so certbot runs every time: it reuses the existing
# certificate (--keep-until-expiring) and puts the HTTPS part of the config back.
if true; then
  SERVER_IP="$(curl -fsS -4 https://api.ipify.org || true)"
  DNS_IP="$(getent ahostsv4 "$DOMAIN" | awk 'NR==1{print $1}')"
  if [ ! -d "/etc/letsencrypt/live/$DOMAIN" ] && [ "$DNS_IP" != "$SERVER_IP" ]; then
    echo "Note: $DOMAIN points to '${DNS_IP:-nothing yet}', this server is '$SERVER_IP'."
    echo "      Fine if it is a Cloudflare proxy address; otherwise check the DNS record."
  fi
  certbot --nginx -n --agree-tos -m "$EMAIL" -d "$DOMAIN" --redirect --keep-until-expiring || {
    echo
    echo "The certificate could not be issued. Usually the DNS record is missing or not active yet."
    echo "In Cloudflare: an A record '${DOMAIN%%.*}' -> $SERVER_IP, proxy status 'DNS only' (grey cloud)."
    echo "Wait a few minutes, then run the same install command again."
    exit 1
  }
fi

step "Check"
sleep 2
curl -fsS "https://$DOMAIN/health" && echo " <- the site answers"

if ! manage shell -c "from django.contrib.auth import get_user_model as g; exit(0 if g().objects.filter(is_superuser=True).exists() else 1)"; then
  step "Create your login for https://$DOMAIN"
  manage createsuperuser </dev/tty
fi

echo
echo "Done. Open https://$DOMAIN and log in."
echo "API keys go in $ENV_FILE (nano $ENV_FILE), then: systemctl restart behobby"
