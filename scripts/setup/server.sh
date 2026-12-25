#!/usr/bin/env bash
#
# Everything on one small server: the app and its database, the receiver the
# car streams to, and the web server in front. Run by cloud.sh; to run by hand
# on a fresh Ubuntu 24.04 box, put the answers in /etc/ev-analyzer/answers.env
# (DOMAIN, APP_PASSCODE, TESLA_CLIENT_ID, TESLA_CLIENT_SECRET) and:
#
#   sudo bash /opt/ev-analyzer/scripts/setup/server.sh
#
# Safe to run again: it carries on, and keeps the keys, the certificate and
# the trips.
set -euo pipefail
ETC=/etc/ev-analyzer SRC=/opt/ev-analyzer DATA=/var/lib/ev-analyzer LIB=/usr/local/lib/ev-analyzer
LOG=/var/log/ev-setup.log
STEP=0
say() { STEP=$((STEP + 1)); printf '\n\033[1m[%s/7] %s\033[0m\n' "$STEP" "$*"; }
die() { printf '\n\033[31mSTOPPED: %s\033[0m\n' "$*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run with sudo"
trap 'die "this step did not finish. The details are in $LOG. Running the same line again carries on from here."' ERR
mkdir -p "$ETC"; chmod 700 "$ETC"
[ -f "$ETC/answers.env" ] || die "no answers in $ETC/answers.env"
# shellcheck disable=SC1091
. "$ETC/answers.env"
for v in DOMAIN APP_PASSCODE TESLA_CLIENT_ID TESLA_CLIENT_SECRET; do
  [ -n "${!v:-}" ] || die "$v is missing in $ETC/answers.env"
done
[[ "$DOMAIN" =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]] || die "'$DOMAIN' is not a web name"
[ "${#APP_PASSCODE}" -ge 6 ] || die "the passcode needs 6 characters or more: this app is on the open internet"
CAR_HOST="telemetry.$DOMAIN"
HERE=$(cd "$(dirname "$0")" && pwd)

say "Preparing the server"
if [ "$(free -m | awk '/Mem:/{print $2}')" -lt 2048 ] && [ ! -f /swapfile ]; then
  { fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap -q /swapfile && swapon /swapfile \
    && echo '/swapfile none swap sw 0 0' >> /etc/fstab; } >>"$LOG" 2>&1 || echo "  (no swap: carrying on)"
fi
# Before Docker first starts. Google's network carries 1460-byte packets, not
# Docker's 1500; and strangers knock on an open port for years, so logs are capped.
mkdir -p /etc/docker
[ -f /etc/docker/daemon.json ] || echo '{"mtu":1460,"log-driver":"json-file","log-opts":{"max-size":"10m","max-file":"3"}}' > /etc/docker/daemon.json
export DEBIAN_FRONTEND=noninteractive
APT=(apt-get -o DPkg::Lock::Timeout=300 -qq)
# Ubuntu updates itself when it likes, and holds apt while it does.
apt_try() { local i; for i in 1 2 3 4 5 6 7 8; do "${APT[@]}" "$@" && return 0; sleep 15; done; return 1; }
{ apt_try update
  apt_try install -y docker.io docker-buildx git curl jq openssl certbot nginx libnginx-mod-stream ca-certificates bind9-dnsutils \
    python3-zmq python3-requests; } >>"$LOG" 2>&1
systemctl enable --now docker >>"$LOG" 2>&1

say "Checking that your web name points here"
# Asked of the web name's own servers: the ones in between remember an earlier
# "no such name" for up to half an hour. Those only if it cannot be asked.
dns() {
  local ns a=""
  for ns in $(dig +short +time=3 +tries=2 NS "$DOMAIN" 2>/dev/null | head -2); do
    a=$(dig +short +time=3 +tries=2 "@$ns" A "$1" 2>/dev/null | grep -E '^[0-9.]+$' | paste -sd' ' || true)
    [ -z "$a" ] || break
  done
  [ -n "$a" ] || a=$(curl -fsS -m 10 "https://dns.google/resolve?name=$1&type=A" | jq -r '[.Answer[]? | select(.type==1) | .data] | join(" ")' || true)
  printf '%s' "$a"
}
IP=${SERVER_IP:-$(curl -fsS -m 5 -H 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip 2>/dev/null \
  || curl -fsS -m 10 https://api.ipify.org)}
if [ -z "${SKIP_DNS_CHECK:-}" ]; then
  for h in "$DOMAIN" "$CAR_HOST"; do
    got=$(dns "$h")
    [ "$got" = "$IP" ] || die "$h points to '${got:-nothing}', not to this server ($IP).
  In Cloudflare > DNS, it needs a record of type A with $IP, and the cloud
  must be GREY (DNS only). Then run the same line again."
    echo "  $h -> $IP ✓"
  done
fi

say "Security certificate"
mkdir -p /var/www/certbot
rm -f /etc/nginx/sites-enabled/default
cat > /etc/nginx/sites-available/ev-http <<EOF
server {
  listen 80 default_server;
  server_name _;
  location /.well-known/acme-challenge/ { root /var/www/certbot; }
  location / { return 301 https://$DOMAIN\$request_uri; }
}
EOF
ln -sf /etc/nginx/sites-available/ev-http /etc/nginx/sites-enabled/ev-http
if [ ! -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]; then
  rm -f /etc/nginx/sites-enabled/ev-https /etc/nginx/modules-enabled/99-ev-stream.conf
  nginx -t >>"$LOG" 2>&1; systemctl enable nginx >>"$LOG" 2>&1; systemctl restart nginx
fi
# One made before this web server was here renews by taking port 80 itself,
# which nginx now holds: from now on through nginx.
for h in "$DOMAIN" "$CAR_HOST"; do
  R="/etc/letsencrypt/renewal/$h.conf"
  if [ -f "$R" ] && grep -q '^authenticator = standalone' "$R"; then
    sed -i 's/^authenticator = standalone/authenticator = webroot\nwebroot_path = \/var\/www\/certbot,/; /^\[\[webroot_map\]\]/,$d' "$R"
    printf '[[webroot_map]]\n%s = /var/www/certbot\n' "$h" >> "$R"
  fi
done
# One each: the car's certificate is named after the host the car is told.
for h in "$DOMAIN" "$CAR_HOST"; do
  [ -f "/etc/letsencrypt/live/$h/fullchain.pem" ] || certbot certonly --webroot -w /var/www/certbot \
    --non-interactive --agree-tos --register-unsafely-without-email -d "$h" ${CERTBOT_ARGS:-} >>"$LOG" 2>&1 \
    || die "could not get the certificate for $h. $(grep -aE 'Detail:|Error' "$LOG" | tail -1)"
  echo "  $h ✓"
done
cat > /etc/nginx/sites-available/ev-https <<EOF
server {
  listen 127.0.0.1:8444 ssl http2;
  server_name $DOMAIN;
  ssl_certificate /etc/letsencrypt/live/$DOMAIN/fullchain.pem;
  ssl_certificate_key /etc/letsencrypt/live/$DOMAIN/privkey.pem;
  add_header Strict-Transport-Security "max-age=31536000" always;
  client_max_body_size 25m;
  # Compressed: about a quarter of the size, against the free 1 GB a month.
  # The live stream (text/event-stream) is not listed, so it is never held back.
  gzip on; gzip_proxied any; gzip_min_length 600; gzip_comp_level 5;
  gzip_types text/css application/javascript text/javascript application/json image/svg+xml application/manifest+json;
  location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For \$remote_addr;
    proxy_set_header Connection "";
    proxy_read_timeout 300s;
  }
}
EOF
ln -sf /etc/nginx/sites-available/ev-https /etc/nginx/sites-enabled/ev-https
# The car and the browser both come to port 443. The car's connection has to
# reach the receiver untouched (it proves itself with its own certificate), so
# the two are told apart by the name asked for, before anything is decrypted.
cat > /etc/nginx/modules-enabled/99-ev-stream.conf <<EOF
stream {
  map \$ssl_preread_server_name \$ev_to { $DOMAIN 127.0.0.1:8444; default 127.0.0.1:8443; }
  server { listen 443; ssl_preread on; proxy_pass \$ev_to; proxy_timeout 24h; proxy_connect_timeout 10s; }
}
EOF
cat > /etc/letsencrypt/renewal-hooks/deploy/ev-nginx.sh 2>/dev/null <<'EOF' || true
#!/bin/sh
systemctl reload nginx
EOF
chmod +x /etc/letsencrypt/renewal-hooks/deploy/ev-nginx.sh
nginx -t >>"$LOG" 2>&1 || die "the web server's settings were refused (see $LOG)"
systemctl enable nginx >>"$LOG" 2>&1; systemctl restart nginx

say "Building the app (about 3 minutes)"
mkdir -p /etc/tesla/keys "$DATA" "$LIB"; chmod 700 /etc/tesla/keys; chown 1000:1000 "$DATA"
KEY=/etc/tesla/keys/private-key.pem
[ -f "$KEY" ] || { openssl ecparam -name prime256v1 -genkey -noout -out "$KEY"; chmod 600 "$KEY"; }
PUB=$(openssl ec -in "$KEY" -pubout 2>/dev/null | awk '{printf "%s\\n", $0}')
[ -s "$ETC/sync.key" ] || { umask 077; openssl rand -hex 24 > "$ETC/sync.key"; umask 022; }
SYNC_KEY=$(cat "$ETC/sync.key")
git -C "$SRC" rev-parse --abbrev-ref HEAD > "$ETC/branch"
umask 077
cat > "$ETC/app.env" <<EOF
EV_ONE_SERVER=1
DATABASE_URL=sqlite:////app/data/tesla_analyzer.db
APP_PASSCODE=$APP_PASSCODE
SYNC_KEY=$SYNC_KEY
TESLA_CLIENT_ID=$TESLA_CLIENT_ID
TESLA_CLIENT_SECRET=$TESLA_CLIENT_SECRET
TESLA_API_BASE_URL=https://fleet-api.prd.na.vn.cloud.tesla.com
TESLA_PARTNER_DOMAIN=$DOMAIN
TESLA_PUBLIC_KEY=$PUB
EOF
# Optional extras (GOOGLE_MAPS_KEY=... and so on), kept across re-runs.
[ -f "$ETC/extra.env" ] && cat "$ETC/extra.env" >> "$ETC/app.env"
umask 022
install -m 755 "$HERE/ev" /usr/local/bin/ev
install -m 644 "$SRC/scripts/telemetry/02-configure-vehicle.sh" "$SRC/scripts/telemetry/bridge.py" "$LIB/"
ev install >>"$LOG" 2>&1 || die "the app did not start. $(docker logs --tail 3 ev-app 2>&1 | tail -3)"
echo "  running ✓"

say "Setting up the receiver for the car"
# This box reaches its own names directly.
HOSTS=$(grep -v ' # ev-analyzer$' /etc/hosts || true)
printf '%s\n127.0.0.1 %s %s # ev-analyzer\n' "$HOSTS" "$DOMAIN" "$CAR_HOST" > /etc/hosts
TELEMETRY_HOST="$CAR_HOST" APP_URL="https://$DOMAIN" SYNC_KEY="$SYNC_KEY" LE_EMAIL="" SKIP_DNS_CHECK=1 \
  FT_LISTEN=127.0.0.1 FT_PORT=8443 RAW_BASE="file://$LIB" \
  bash "$SRC/scripts/telemetry/01-vm-setup.sh" </dev/null >>"$LOG" 2>&1 \
  || { sleep 1; WHY=$(sed -n '/ starting ===$/h;//!H;${x;p}' "$LOG" | grep -a 'ERROR:' | tail -1 || true)
       die "the receiver did not start. ${WHY:-$(tail -n 3 "$LOG")}"; }
# Tesla's own build of its signing program; without it the configure script
# compiles one, which takes this small a server a quarter of an hour.
if [ ! -x /usr/local/bin/tesla-http-proxy ]; then
  { docker pull -q tesla/vehicle-command:latest && docker rm -f ev-vc; docker create --name ev-vc tesla/vehicle-command:latest \
    && docker cp ev-vc:/usr/local/bin/tesla-http-proxy /usr/local/bin/ && docker rm ev-vc \
    && docker rmi tesla/vehicle-command:latest; } >>"$LOG" 2>&1 || true
fi
echo "  running ✓"

say "Keeping it going by itself"
unit() {   # unit <name> <what> <timer line>
  printf '[Unit]\nDescription=EV Analyzer: %s\n[Service]\nType=oneshot\nExecStart=/usr/local/bin/ev %s\n' "$1" "$2" > "/etc/systemd/system/ev-$1.service"
  printf '[Unit]\nDescription=EV Analyzer: %s\n[Timer]\n%s\n[Install]\nWantedBy=timers.target\n' "$1" "$3" > "/etc/systemd/system/ev-$1.timer"
}
unit connect connect $'OnBootSec=2min\nOnUnitInactiveSec=1min\nAccuracySec=10s'
unit tick tick $'OnBootSec=5min\nOnUnitActiveSec=30min'
unit backup backup $'OnCalendar=*-*-* 19:10:00\nPersistent=true'
unit update update $'OnCalendar=*-*-* 19:30:00\nRandomizedDelaySec=1h\nPersistent=true'
systemctl daemon-reload
systemctl enable --now certbot.timer ev-connect.timer ev-tick.timer ev-backup.timer >>"$LOG" 2>&1
if [ "${AUTO_UPDATE:-yes}" = no ]; then systemctl disable --now ev-update.timer >>"$LOG" 2>&1 || true
else systemctl enable --now ev-update.timer >>"$LOG" 2>&1; fi

say "Last check"
curl -fsS -m 20 ${CURL_ARGS:-} "https://$DOMAIN/api/ping" >/dev/null || die "https://$DOMAIN does not answer"
curl -fsS -m 20 ${CURL_ARGS:-} "https://$DOMAIN/.well-known/appspecific/com.tesla.3p.public-key.pem" \
  | cmp -s - /etc/tesla/keys/public-key.pem || die "the app shows another key than this server's"
echo "  the app answers, with this server's key ✓"
trap - ERR
printf '\n\033[32m\033[1mDone.\033[0m Open  https://%s  on your phone, enter your passcode,\nand follow the checklist there.\n\n' "$DOMAIN"
