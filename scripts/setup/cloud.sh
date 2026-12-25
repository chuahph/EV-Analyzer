#!/usr/bin/env bash
#
# EV Analyzer on your own free Google server. In Google Cloud Shell:
#
#   bash <(curl -sL https://chuahph.github.io/EV-Analyzer/setup)
#
# It asks four things, makes the server, and sets everything up on it. Safe to
# run again after anything goes wrong or the page closes: it carries on.
set -euo pipefail
REPO=${EV_REPO:-https://github.com/chuahph/EV-Analyzer} BRANCH=${EV_BRANCH:-main}
# The free tier covers one e2-micro, in one of three US regions, with 30 GB of
# standard disk. Nothing else is ever created here.
REGION=us-central1 ZONE=${EV_ZONE:-us-central1-a} VM=ev-analyzer
SAVE="$HOME/.ev-analyzer"
b() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
die() { printf '\n\033[31m%s\033[0m\n\nThen paste the same line again: it carries on from here.\n' "$*" >&2; exit 1; }
g() { gcloud --quiet --project "$PROJECT" "$@"; }
trap 'die "Something went wrong on the line above."' ERR
command -v gcloud >/dev/null || die "Run this in Google Cloud Shell: https://shell.cloud.google.com"
[ -t 0 ] || die "Paste the whole line, starting with: bash <("
umask 077; touch "$SAVE"
# shellcheck disable=SC1090
. "$SAVE"
keep() { local v=$1; { grep -v "^$v=" "$SAVE" || true; printf '%s=%q\n' "$v" "${!v}"; } > "$SAVE.new"; mv "$SAVE.new" "$SAVE"; }
# ask <variable> <question> <check: a regular expression> <what is wrong> [hidden]
ask() {
  local v=$1 have=${!1:-} in
  while :; do
    if [ -n "${5:-}" ]; then read -rsp "$2${have:+ [Enter keeps the last one]}: " in; echo
    else read -rp "$2${have:+ [$have]}: " in; fi
    in=$(printf '%s' "${in:-$have}" | tr -d '[:space:]')
    [ "$v" = DOMAIN ] && in=$(printf '%s' "$in" | tr 'A-Z' 'a-z' | sed 's#^https\?://##; s#/.*##; s#^www\.##')
    if [[ "$in" =~ $3 ]]; then printf -v "$v" '%s' "$in"; keep "$v"; return; fi
    echo "  $4"
  done
}

# Afterwards, the same line with a word at the end: map, status or update.
if [ -n "${1:-}" ]; then
  [ -n "${PROJECT:-}" ] || die "There is no server of yours here yet. Paste the line without '$1' first."
  on() { g compute ssh "$VM" --zone="$ZONE" --command "$1"; }
  case "$1" in
    map)
      GOOGLE_MAPS_KEY="" GOOGLE_MAPS_MAP_ID=""
      read -rp "Google Maps key (starts with AIza): " GOOGLE_MAPS_KEY
      read -rp "Map ID (Enter to skip): " GOOGLE_MAPS_MAP_ID
      GOOGLE_MAPS_KEY=$(tr -d '[:space:]' <<<"$GOOGLE_MAPS_KEY") GOOGLE_MAPS_MAP_ID=$(tr -d '[:space:]' <<<"$GOOGLE_MAPS_MAP_ID")
      [[ "$GOOGLE_MAPS_KEY" =~ ^AIza[A-Za-z0-9_-]{20,}$ ]] || die "That does not look like a Google key. It starts with AIza."
      [[ "$GOOGLE_MAPS_MAP_ID" =~ ^[A-Za-z0-9_-]*$ ]] || die "That does not look like a Map ID."
      on "sudo ev set GOOGLE_MAPS_KEY=$GOOGLE_MAPS_KEY GOOGLE_MAPS_MAP_ID=$GOOGLE_MAPS_MAP_ID" ;;
    status) on "sudo ev status" ;;
    update) on "sudo ev update" ;;
    *) die "Use map, status or update, or nothing to set up." ;;
  esac
  exit 0
fi

b "EV Analyzer setup"
echo "Have ready: your web name, and the Client ID and Client Secret from developer.tesla.com."

b "1 of 5  Four questions"
ask DOMAIN "Your web name, e.g. my-ev.xyz" '^[a-z0-9-]+(\.[a-z0-9-]+)+$' "That does not look like a web name (like my-ev.xyz)."
ask TESLA_CLIENT_ID "Tesla Client ID" '^[A-Za-z0-9-]{20,}$' "The Client ID is longer than that. Copy all of it."
ask TESLA_CLIENT_SECRET "Tesla Client Secret (hidden as you paste)" '^[[:graph:]]{12,}$' "The Client Secret is longer than that. Copy all of it." hidden
ask APP_PASSCODE "Make up a passcode for your app (6 or more)" '^[^[:space:]]{6,}$' "Use 6 characters or more, no spaces."

b "2 of 5  Your Google project"
# One made earlier and deleted since: start again with a new one.
if [ -n "${PROJECT:-}" ]; then
  ST=$(gcloud --quiet projects describe "$PROJECT" --format='value(lifecycleState)' 2>/dev/null || true)
  if [ "$ST" = DELETE_REQUESTED ]; then PROJECT="" ZONE=${EV_ZONE:-us-central1-a}; fi
fi
if [ -z "${PROJECT:-}" ]; then
  PROJECT=${EV_PROJECT:-ev-analyzer-$(od -An -N3 -tx1 /dev/urandom | tr -d ' \n')}
  gcloud --quiet projects describe "$PROJECT" >/dev/null 2>&1 \
    || gcloud --quiet projects create "$PROJECT" --name="EV Analyzer" >/dev/null \
    || die "Google did not let a project be made. Open https://console.cloud.google.com once and accept the terms."
  keep PROJECT
fi
ok "project $PROJECT"
billed() { [ "$(gcloud billing projects describe "$PROJECT" --format='value(billingEnabled)' 2>/dev/null)" = True ]; }
if ! billed; then
  ACC=$(gcloud billing accounts list --filter='open=true' --format='value(name.basename())' 2>/dev/null | head -1)
  [ -n "$ACC" ] || die "Google needs a card before it gives out its free server.
Add one here:  https://console.cloud.google.com/billing/create"
  gcloud --quiet billing projects link "$PROJECT" --billing-account="$ACC" >/dev/null
fi
ok "billing is on (needed even for the free server)"
g services enable compute.googleapis.com billingbudgets.googleapis.com >/dev/null
ok "server service is on"
# A mail once the month's cost reaches 1, and again at 5, in the account's currency. It warns; Google has no switch
# that stops charges.
ACC=$(gcloud billing projects describe "$PROJECT" --format='value(billingAccountName.basename())')
BUDGETS=$(gcloud --quiet billing budgets list --billing-project="$PROJECT" --billing-account="$ACC" --format='value(displayName)' 2>/dev/null || true)
if grep -qx "EV Analyzer" <<<"$BUDGETS" \
   || gcloud --quiet billing budgets create --billing-project="$PROJECT" --billing-account="$ACC" --display-name="EV Analyzer" --budget-amount=5 \
        --filter-projects="projects/$PROJECT" --threshold-rule=percent=0.2 --threshold-rule=percent=1.0 >/dev/null 2>&1; then
  ok "budget alert: Google mails you once the cost reaches 1 (in your currency)"
else
  echo "  ! No budget alert could be made. Make one here: https://console.cloud.google.com/billing/budgets"
fi

b "3 of 5  Your server"
g compute addresses describe ev-ip --region=$REGION >/dev/null 2>&1 \
  || g compute addresses create ev-ip --region=$REGION --network-tier=STANDARD >/dev/null
IP=$(g compute addresses describe ev-ip --region=$REGION --format='value(address)')
ok "address $IP"
g compute firewall-rules describe ev-web >/dev/null 2>&1 \
  || g compute firewall-rules create ev-web --allow=tcp:80,tcp:443 --target-tags=ev-analyzer >/dev/null
make_vm() {
  g compute instances create $VM --zone="$1" --machine-type=e2-micro \
    --image-family=ubuntu-2404-lts-amd64 --image-project=ubuntu-os-cloud \
    --boot-disk-size=30GB --boot-disk-type=pd-standard \
    --address="$IP" --network-tier=STANDARD --tags=ev-analyzer \
    --shielded-secure-boot --no-service-account --no-scopes 2>&1
}
if ! g compute instances describe $VM --zone="$ZONE" >/dev/null 2>&1; then
  # One building of the region can be full; the others are just as free.
  MADE=""
  for z in "$ZONE" us-central1-a us-central1-b us-central1-c us-central1-f; do
    if OUT=$(make_vm "$z"); then ZONE=$z MADE=1; break; fi
    grep -qiE 'EXHAUSTED|does not have enough resources|stockout|currently unavailable' <<<"$OUT" || break
    echo "  $z is full just now, trying another"
  done
  [ -n "$MADE" ] || die "Google did not make the server: $(tail -3 <<<"$OUT")"
  keep ZONE
fi
ok "server made (e2-micro, the free size)"

b "4 of 5  Point your web name at it"
# Asked of the web name's own servers: the ones in between remember "no such
# name", asked for just before you add it, for up to half an hour.
dns() {
  local ns a=""
  if command -v dig >/dev/null; then
    for ns in $(dig +short +time=3 +tries=2 NS "$DOMAIN" 2>/dev/null | head -2); do
      a=$(dig +short +time=3 +tries=2 "@$ns" A "$1" 2>/dev/null | grep -E '^[0-9.]+$' | paste -sd' ' || true)
      [ -z "$a" ] || break
    done
  fi
  [ -n "$a" ] || a=$(curl -fsS -m 10 "https://dns.google/resolve?name=$1&type=A" 2>/dev/null | grep -o '"data": *"[0-9.]*"' | grep -o '[0-9][0-9.]*' | paste -sd' ' || true)
  printf '%s' "$a"
}
pointed() { [ "$(dns "$DOMAIN")" = "$IP" ] && [ "$(dns "telemetry.$DOMAIN")" = "$IP" ]; }
if ! pointed; then
  cat <<EOF
In Cloudflare open your web name > DNS > Records, and add these two:

   Type   Name         IPv4 address       Cloud
   A      @            $IP      grey (DNS only)
   A      telemetry    $IP      grey (DNS only)

  Example for the first: Add record > Type A > Name @ > IPv4 address $IP
  > click the orange cloud so it turns grey > Save. Then the same for telemetry.

Waiting for them. This goes on by itself; it can take a few minutes.
EOF
  for i in $(seq 1 180); do
    if pointed; then break; fi
    [ $((i % 6)) -ne 0 ] || printf '\r  now: %s -> %s, telemetry -> %s        ' "$DOMAIN" "$(dns "$DOMAIN" | sed 's/^$/nothing yet/')" "$(dns "telemetry.$DOMAIN" | sed 's/^$/nothing yet/')"
    sleep 10
  done
  echo
  pointed || die "The records do not show $IP yet. Check both, with the cloud grey."
fi
ok "$DOMAIN and telemetry.$DOMAIN point to your server"

b "5 of 5  Installing (about 10 minutes, leave this open)"
run() { g compute ssh "$VM" --zone="$ZONE" --ssh-flag=-oServerAliveInterval=20 --command "$1"; }
for i in $(seq 1 12); do run true </dev/null >/dev/null 2>&1 && break; [ "$i" -lt 12 ] || die "The server does not answer yet. Wait a minute."; sleep 10; done
# Through the encrypted connection, never in the server's settings page.
for v in DOMAIN APP_PASSCODE TESLA_CLIENT_ID TESLA_CLIENT_SECRET; do printf '%s=%q\n' "$v" "${!v}"; done \
  | run 'sudo install -d -m 700 /etc/ev-analyzer && sudo tee /etc/ev-analyzer/answers.env >/dev/null && sudo chmod 600 /etc/ev-analyzer/answers.env'
# On its own on the server, so a closed page or lost signal does not stop it.
run "sudo bash -c '
  command -v git >/dev/null || { apt-get -o DPkg::Lock::Timeout=300 -qq update && apt-get -o DPkg::Lock::Timeout=300 -qq install -y git; } >/dev/null 2>&1
  [ -d /opt/ev-analyzer/.git ] || git clone -q --depth 1 -b $BRANCH $REPO /opt/ev-analyzer
  if ! systemctl is-active -q ev-setup; then
    git -C /opt/ev-analyzer fetch -q --depth 1 origin $BRANCH && git -C /opt/ev-analyzer reset -q --hard FETCH_HEAD
    rm -f /run/ev-setup.out; systemctl reset-failed ev-setup 2>/dev/null
    systemd-run -q --unit=ev-setup -p StandardOutput=file:/run/ev-setup.out -p StandardError=file:/run/ev-setup.out bash /opt/ev-analyzer/scripts/setup/server.sh
  fi
  touch /run/ev-setup.out; tail -n +1 -f /run/ev-setup.out & t=\$!
  while systemctl is-active -q ev-setup; do sleep 2; done
  sleep 2; kill \$t; grep -q \"^.*Done\\.\" /run/ev-setup.out'" </dev/null \
  || die "The install stopped: see the red line above."

cat <<EOF
  Now, on your phone:
    1. Open https://$DOMAIN and enter your passcode
    2. Follow the checklist: sign in with Tesla, then approve the key

  IMPORTANT, once: Google's 90-day trial must become a normal account, or it
  switches the server off when the trial ends. The free server stays free:
    https://console.cloud.google.com/billing  >  Upgrade / Activate full account

EOF
rm -f "$SAVE.new"
