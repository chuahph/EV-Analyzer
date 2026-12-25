#!/usr/bin/env bash
#
# Move an existing set-up (the app on Render, the receiver on this box) onto
# this box alone. On the receiver box:
#
#   curl https://<your-app>/move | sudo bash
#
# Short enough to type: Google's SSH window cannot paste on a phone. The app's
# settings come from the app itself once you tap Allow on https://<your-app>/allow.
#
# It keeps the web name, the Tesla app and the car's key, so the car needs no
# new approval. Render and its database are only read, never changed. If the
# last part fails it puts the receiver back by itself; to go back later:
#
#   sudo ev-move back
set -euo pipefail
REPO=${EV_REPO:-https://github.com/chuahph/EV-Analyzer} BRANCH=${EV_BRANCH:-main}
SRC=/opt/ev-analyzer ETC=/etc/ev-analyzer BAK=/root/ev-before-move LOG=/var/log/ev-move.log
b() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
SAFE="Nothing has been changed on your current set-up."
die() { printf '\n\033[31mSTOPPED: %s\033[0m\n%s\n' "$*" "$SAFE" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "type sudo before bash"

# The phone's SSH window closes when you look at another app, and would take the
# move down with it. So the work runs on its own, and this only shows it:
# "sudo ev-move" picks up the view, also while the app itself is away.
SHOW=/var/log/ev-move.out ME=/usr/local/bin/ev-move
if [ "${1:-}" = back ]; then
  [ -f "$BAK/back.sh" ] || die "there is nothing to go back to"
  ! systemctl is-active -q ev-move || die "the move is still running; wait for it to end"
  exec bash "$BAK/back.sh"
fi
if [ "${EV_MOVE:-}" != run ]; then
  if [ -f "$ETC/running" ] && [ -z "${MOVE_AGAIN:-}" ] && [ -s "$SHOW" ] && ! systemctl is-active -q ev-move; then cat "$SHOW"; exit 0; fi
  if ! systemctl is-active -q ev-move; then
    [ -r /etc/tesla/bridge.env ] || die "this is not the server your car sends to"
    # shellcheck disable=SC1091
    APP=$(. /etc/tesla/bridge.env; echo "${APP_URL%/}")
    curl -fsS -m 90 "$APP/move" -o "$ME.new" || die "your app at $APP does not answer. Wait a minute, then type:  sudo ev-move"
    chmod 755 "$ME.new"; mv "$ME.new" "$ME"
    (umask 077; : > "$SHOW")
    KEEP=(); for v in EV_REPO EV_BRANCH EV_DOMAIN SERVER_IP MOVE_ANSWERS MOVE_AGAIN; do [ -z "${!v:-}" ] || KEEP+=(-E "$v=${!v}"); done
    systemctl reset-failed ev-move 2>/dev/null || true
    systemd-run -q --collect --unit=ev-move -E EV_MOVE=run -E HOME=/root "${KEEP[@]}" \
      -p StandardOutput=append:$SHOW -p StandardError=append:$SHOW bash $ME </dev/null
  fi
  printf '\nIf this window closes, open it again and type:  sudo ev-move\nThe work goes on by itself.\n'
  tail -n +1 -f "$SHOW" </dev/null & T=$!
  while systemctl is-active -q ev-move; do sleep 1; done
  sleep 1; kill "$T" 2>/dev/null || true
  exit 0
fi
trap 'die "something went wrong; the details are in $LOG"' ERR
# The app's own files must stay readable to the container's user, so only files
# holding secrets are made private, one by one.
umask 022; touch "$LOG"; chmod 600 "$LOG"; exec 3>>"$LOG"; echo "=== $(date -Is)" >&3

b "1 of 6  Checking this server"
[ -f "$ETC/running" ] && [ -z "${MOVE_AGAIN:-}" ] && die "the app already runs on this server (sudo ev status)"
[ -r /etc/tesla/bridge.env ] && [ -f /etc/tesla/keys/private-key.pem ] || die "this is not the server your car sends to"
# shellcheck disable=SC1091
. /etc/tesla/bridge.env
APP=${APP_URL%/} CAR_HOST=${TELEMETRY_HOST:-}
DOMAIN=${EV_DOMAIN:-${CAR_HOST#*.}}
[ -n "$CAR_HOST" ] && [ "$CAR_HOST" = "telemetry.$DOMAIN" ] || die "the car's address here is '$CAR_HOST'. This needs it to be telemetry.<your web name>"
. /etc/os-release; [ "${VERSION_ID:-}" = 24.04 ] || die "this server has ${PRETTY_NAME:-another system}, not Ubuntu 24.04"
FREE=$(df --output=avail -BM / | tail -1 | tr -dc 0-9); [ "$FREE" -ge 5000 ] || die "only ${FREE} MB of disk is free; it needs 5000"
# The car approved the key made here. The app must show the same one, or the
# approval would not carry over.
OLDKEY=$(curl -fsS -m 90 "$APP/.well-known/appspecific/com.tesla.3p.public-key.pem" 2>&3 || true)
MYKEY=$(openssl ec -in /etc/tesla/keys/private-key.pem -pubout 2>/dev/null)
[ -n "$OLDKEY" ] || die "your app at $APP does not answer. Open it once, wait a minute, then type:  sudo ev-move"
[ "$(tr -d '[:space:]' <<<"$OLDKEY")" = "$(tr -d '[:space:]' <<<"$MYKEY")" ] || die "your app shows another key than this server's; the car would need approving again. Tell the person helping you"
ok "$DOMAIN, with the key your car already trusts"

b "2 of 6  Your settings"
cat <<EOF
On your phone open   $APP/allow
and tap Allow. If it asks for your passcode, enter it, then open that page again.
Waiting. This goes on by itself.
EOF
ANS=$(mktemp /run/ev-move.XXXXXX)   # mktemp makes it private; /run is memory
trap 'rm -f "$ANS"' EXIT
for i in $(seq 1 400); do
  CODE=$(curl -sS -m 90 -H @- -o "$ANS" -w '%{http_code}' "$APP/api/move/settings" <<<"X-Sync-Key: $SYNC_KEY" 2>&3 || true)
  case "$CODE" in
    200) break ;;
    403|401) die "your app does not know this server's key (SYNC_KEY)" ;;
    409) die "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["detail"])' "$ANS")" ;;
  esac
  [ "$i" -lt 400 ] || die "nobody tapped Allow. Type  sudo ev-move  when you are ready"
  sleep 5
done
eval "$(python3 - "$ANS" <<'PY'
import json, shlex, sys
d = json.load(open(sys.argv[1]))
for k in ("TESLA_CLIENT_ID", "TESLA_CLIENT_SECRET", "APP_PASSCODE", "COPY_FROM"):
    print(f"{k}={shlex.quote(d[k])}")
print("EXTRA=" + shlex.quote("".join(f"{k}={v}\n" for k, v in d["extra"].items())))
print("NAMES=" + shlex.quote(", ".join(d["extra"])))
PY
)"
rm -f "$ANS"
[ -n "$TESLA_CLIENT_ID" ] && [ -n "$TESLA_CLIENT_SECRET" ] && [ -n "$APP_PASSCODE" ] || die "your app did not send its settings"
ok "received${NAMES:+, with $NAMES}"
[ -n "$COPY_FROM" ] || ok "starting with an empty history"

b "3 of 6  Getting everything ready (about 10 minutes; your app stays up)"
if [ "$(free -m | awk '/Mem:/{print $2}')" -lt 2048 ] && [ ! -f /swapfile ]; then
  { fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap -q /swapfile && swapon /swapfile \
    && echo '/swapfile none swap sw 0 0' >> /etc/fstab; } >&3 2>&1 || true
fi
export DEBIAN_FRONTEND=noninteractive
APT=(apt-get -o DPkg::Lock::Timeout=300 -qq)
# Ubuntu updates itself when it likes, and holds apt while it does.
apt_try() { local i; for i in 1 2 3 4 5 6 7 8; do "${APT[@]}" "$@" && return 0; sleep 15; done; return 1; }
{ apt_try update; apt_try install -y git docker-buildx bind9-dnsutils; } >&3 2>&1
[ -d "$SRC/.git" ] || git clone -q --depth 1 -b "$BRANCH" "$REPO" "$SRC" >&3 2>&1
git -C "$SRC" fetch -q --depth 1 origin "$BRANCH" >&3 2>&1; git -C "$SRC" reset -q --hard FETCH_HEAD
H=$(git -C "$SRC" rev-parse HEAD)
chmod -R go+rX "$SRC"
docker build -q -t "ev-analyzer:$H" "$SRC" >&3 2>&1
ok "the app is built"
NEW=/var/lib/ev-analyzer
copy() {   # into a fresh file; only one that arrived whole is kept
  mkdir -p "$NEW"; chmod 755 "$NEW"; chown 1000:1000 "$NEW"; rm -f "$NEW"/moving.db*
  (umask 077; printf 'COPY_FROM=%s\n' "$COPY_FROM" > /run/ev-copy.env)
  docker run --rm --user 1000:1000 -v "$NEW":/app/data --env-file /run/ev-copy.env \
    -e DATABASE_URL=sqlite:////app/data/moving.db "ev-analyzer:$H" python -m app.copy_db 2>&1 | tee -a "$LOG" | tail -1
  local r=${PIPESTATUS[0]}; rm -f /run/ev-copy.env; return "$r"
}
if [ -n "$COPY_FROM" ]; then
  [ ! -f "$NEW/tesla_analyzer.db" ] || die "there is already data in $NEW"
  OUT=$(copy) || die "your history did not come across: ${OUT:-no answer}"
  ok "trial run of your history: $OUT"; rm -f "$NEW"/moving.db*
fi

b "4 of 6  Keeping a way back"
mkdir -p "$BAK"; chmod 700 "$BAK"
[ -f "$BAK/files.tgz" ] || tar czf "$BAK/files.tgz" -C / etc/tesla etc/fleet-telemetry etc/letsencrypt opt/tesla-bridge etc/systemd/system/tesla-bridge.service etc/hosts 2>&3
cp "$SRC/scripts/telemetry/01-vm-setup.sh" "$SRC/scripts/telemetry/bridge.py" "$BAK/"
cat > "$BAK/back.sh" <<EOF
#!/usr/bin/env bash
# Puts the receiver back as it was before the move.
set -u
for t in connect tick backup update; do systemctl disable --now ev-\$t.timer >/dev/null 2>&1; done
docker rm -f ev-app >/dev/null 2>&1
systemctl disable --now nginx >/dev/null 2>&1
rm -f /etc/nginx/modules-enabled/99-ev-stream.conf /etc/nginx/sites-enabled/ev-http /etc/nginx/sites-enabled/ev-https /etc/letsencrypt/renewal-hooks/deploy/ev-nginx.sh $ETC/running $ETC/connected $NEW/connect.json $NEW/connect.request
sed '/ # ev-analyzer\$/d' /etc/hosts > /run/h && cat /run/h > /etc/hosts
tar xzf $BAK/files.tgz -C / --exclude=etc/hosts
# The trips recorded here are kept, out of the way of another try.
if [ -f $NEW/tesla_analyzer.db ]; then k=$NEW/moved-\$(date +%Y%m%d-%H%M%S); mkdir -p \$k; mv $NEW/tesla_analyzer.db* \$k/; fi
[ -f /usr/local/bin/ev ] && mv /usr/local/bin/ev /usr/local/bin/ev.off
. /etc/tesla/bridge.env
SKIP_DNS_CHECK=1 TELEMETRY_HOST=\$TELEMETRY_HOST APP_URL=\$APP_URL SYNC_KEY=\$SYNC_KEY LE_EMAIL="" RAW_BASE=file://$BAK bash $BAK/01-vm-setup.sh </dev/null >>$LOG 2>&1
s=\$?; [ \$s = 0 ] && echo "The receiver is back as it was." || echo "Could not put it back: see $LOG"
echo "In Cloudflare > DNS, put the record for $DOMAIN back as it was, if you changed it."
exit \$s
EOF
ok "saved in $BAK"

b "5 of 6  Point $DOMAIN at this server"
IP=${SERVER_IP:-$(curl -fsS -m 5 -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip 2>/dev/null || curl -fsS -m 10 https://api.ipify.org)}
dns() {   # dns <name> <type>, from the web name's own servers
  local ns a=""
  for ns in $(dig +short +time=3 +tries=2 NS "$DOMAIN" 2>/dev/null | head -2); do
    a=$(dig +short +time=3 +tries=2 "@$ns" "$2" "$1" 2>/dev/null | grep -E '^[0-9a-fA-F.:]+$' | paste -sd' ' || true)
    [ -z "$a" ] || break
  done
  [ -n "$a" ] || a=$(curl -fsS -m 10 "https://dns.google/resolve?name=$1&type=$2" 2>/dev/null | grep -o '"data": *"[0-9a-fA-F.:]*"' | sed 's/.*"\([^"]*\)"$/\1/' | paste -sd' ' || true)
  printf '%s' "$a"
}
if [ "$(dns "$DOMAIN" A)" != "$IP" ] || [ -n "$(dns "$DOMAIN" AAAA)" ]; then
  cat <<EOF
From here your app is away for about 5 minutes. PARK THE CAR first.

In Cloudflare open $DOMAIN > DNS > Records.
  1. Take a screenshot of the page: it is your way back.
  2. Find the record named  $DOMAIN  (or @) that points to Render. Delete it.
     Leave the one named telemetry alone.
  3. Add record:  Type A   Name @   IPv4 address $IP   cloud GREY (DNS only)

Waiting for it. This goes on by itself.
EOF
  for i in $(seq 1 360); do
    A=$(dns "$DOMAIN" A); A6=$(dns "$DOMAIN" AAAA)
    [ "$A" = "$IP" ] && [ -z "$A6" ] && break
    [ "$i" -lt 360 ] || die "$DOMAIN still points to '${A:-nothing}${A6:+ and $A6}', not to $IP. Put the record right and type:  sudo ev-move , or put it back as it was"
    sleep 10
  done
fi
ok "$DOMAIN points here"

b "6 of 6  Moving"
SAFE="Your car's receiver is being put back."
back() {
  trap - ERR
  printf '\n\033[31mSTOPPED: %s\033[0m\nPutting your car'"'"'s receiver back...\n' "$*" >&2
  bash "$BAK/back.sh"; exit 1
}
trap 'back "the move did not finish; the details are in $LOG"' ERR
mkdir -p "$ETC"; chmod 700 "$ETC"
if [ -n "$COPY_FROM" ]; then
  OUT=$(copy) || back "your history did not come across: ${OUT:-no answer}"
  mv "$NEW/moving.db" "$NEW/tesla_analyzer.db"; rm -f "$NEW"/moving.db*
  ok "$OUT"
fi
(umask 077; touch "$ETC/answers.env" "$ETC/sync.key" "$ETC/extra.env"); chmod 600 "$ETC"/*.env "$ETC/sync.key"
for v in DOMAIN APP_PASSCODE TESLA_CLIENT_ID TESLA_CLIENT_SECRET; do printf '%s=%q\n' "$v" "${!v}"; done > "$ETC/answers.env"
printf '%s' "$SYNC_KEY" > "$ETC/sync.key"
[ -z "$EXTRA" ] || printf '%s' "$EXTRA" >> "$ETC/extra.env"
[ -z "${MOVE_ANSWERS:-}" ] || cat "$MOVE_ANSWERS" >> "$ETC/answers.env"
# The receiver leaves port 443 to the web server, which passes the car through.
docker rm -f fleet-telemetry >&3 2>&1 || true
bash "$SRC/scripts/setup/server.sh" || back "see the red line above"
# The car already has this server's name and key; its settings go out again
# once you have signed in, which does no harm.
cat <<EOF
Now:
  1. On your phone open  https://$DOMAIN , and sign in with Tesla on the
     checklist. The key is approved already.
  2. In Render: your service > Settings > Suspend. Do not delete it yet.
     Two apps asking Tesla about one car get in each other's way.
  3. At cron-job.org, turn off the jobs for $DOMAIN.

Keep Render and Supabase for a week. To go back before then:
  sudo ev-move back
  then put the Cloudflare record back and resume the service in Render.
EOF
