#!/usr/bin/env bash
# Установка панели на Ubuntu 22.04 / 24.04.
# Запуск от root из каталога с проектом:  sudo bash deploy/install.sh example.com
set -euo pipefail

DOMAIN="${1:-}"
APP_DIR="/opt/smshub"
APP_USER="smshub"

if [[ $EUID -ne 0 ]]; then
  echo "Запускать нужно от root: sudo bash deploy/install.sh <домен>"
  exit 1
fi

if [[ -z "$DOMAIN" ]]; then
  echo "Укажите домен: sudo bash deploy/install.sh example.com"
  exit 1
fi

echo "== 1/6 Пакеты =="
apt-get update -qq
apt-get install -y -qq python3 nginx certbot python3-certbot-nginx sqlite3

echo "== 2/6 Пользователь и каталог =="
id -u "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR"
rsync -a --exclude 'data/*.db*' --exclude 'data/*.log' --exclude '__pycache__' \
      --exclude '.git' ./ "$APP_DIR"/
# секреты и база не должны перезаписываться при обновлении
mkdir -p "$APP_DIR/data"
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env" 2>/dev/null || true

echo "== 3/6 systemd =="
install -m 644 "$APP_DIR/deploy/smshub.service" /etc/systemd/system/smshub.service
sed -i "s|WorkingDirectory=.*|WorkingDirectory=$APP_DIR|; s|ExecStart=.*|ExecStart=/usr/bin/python3 $APP_DIR/app.py|" \
    /etc/systemd/system/smshub.service
systemctl daemon-reload
systemctl enable smshub >/dev/null
systemctl restart smshub

echo "== 4/6 nginx =="
install -m 644 "$APP_DIR/deploy/nginx.conf" /etc/nginx/sites-available/smshub
sed -i "s|server_name .*|server_name $DOMAIN www.$DOMAIN;|; s|/opt/smshub/static/|$APP_DIR/static/|" \
    /etc/nginx/sites-available/smshub
ln -sf /etc/nginx/sites-available/smshub /etc/nginx/sites-enabled/smshub
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl reload nginx

echo "== 5/6 HTTPS =="
certbot --nginx -d "$DOMAIN" -d "www.$DOMAIN" --non-interactive --agree-tos \
        --register-unsafely-without-email --redirect || \
        echo "  Сертификат не получен — проверьте DNS и запустите certbot вручную"

echo "== 6/6 Итог =="
if grep -q '^COOKIE_SECURE' "$APP_DIR/.env"; then
  sed -i 's/^COOKIE_SECURE=.*/COOKIE_SECURE=1/' "$APP_DIR/.env"
else
  echo 'COOKIE_SECURE=1' >> "$APP_DIR/.env"
fi
if grep -q '^TRUST_PROXY' "$APP_DIR/.env"; then
  sed -i 's/^TRUST_PROXY=.*/TRUST_PROXY=1/' "$APP_DIR/.env"
else
  echo 'TRUST_PROXY=1' >> "$APP_DIR/.env"
fi
if ! grep -q "^BASE_URL" "$APP_DIR/.env"; then
  echo "BASE_URL=\"https://$DOMAIN\"" >> "$APP_DIR/.env"
else
  sed -i "s|^BASE_URL=.*|BASE_URL=\"https://$DOMAIN\"|" "$APP_DIR/.env"
fi
systemctl restart smshub

echo
echo "Готово: https://$DOMAIN"
echo "Логи:   journalctl -u smshub -f"
echo "Статус: systemctl status smshub"
