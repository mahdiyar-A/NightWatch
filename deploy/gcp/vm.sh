#!/usr/bin/env bash
# One free VM on Google Cloud (e2-micro, Always Free in us-central1/us-east1/us-west1) running the app and Postgres together,
# published over HTTPS through a free Cloudflare tunnel (no domain, no open web port on the VM).
#   usage: [DELETE_AT=2026-12-14T05:00:00Z] deploy/gcp/vm.sh <gcp-project-id>        (run from the repo root; needs a .env with POSTGRES_PASSWORD and the model keys)
set -euo pipefail
PROJECT="${1:?usage: vm.sh <gcp-project-id>}"
ZONE="${ZONE:-us-central1-a}"
NAME="${NAME:-nightwatch}"
DELETE_AT="${DELETE_AT:-2026-12-14T05:00:00Z}"   # the VM and its disk delete themselves at this time (UTC); default is the end of Dec 13 US Eastern
REPO="${REPO:-https://github.com/mahdiyar-A/NightWatch.git}"
[ -f .env ] || { echo ".env not found: copy .env.example and fill it in"; exit 1; }
grep -q '^POSTGRES_PASSWORD=.' .env || { echo "set POSTGRES_PASSWORD in .env"; exit 1; }
# DEPLOY_MODE=demo (default): open, rate-limited demo with the replayable scenarios; no model keys are copied to the VM.
# DEPLOY_MODE=live: your whole .env goes to the VM (real model fleet); NIGHTWATCH_API_KEY is then required.
DEPLOY_MODE="${DEPLOY_MODE:-demo}"
VM_ENV="$(mktemp)"; trap 'rm -f "$VM_ENV"' EXIT
if [ "$DEPLOY_MODE" = "live" ]; then
  grep -q '^NIGHTWATCH_API_KEY=.' .env || { echo "live mode needs NIGHTWATCH_API_KEY in .env"; exit 1; }
  cp .env "$VM_ENV"
else
  { grep '^POSTGRES_PASSWORD=' .env; echo "LLM_PROVIDER=fake"; echo "MAX_PER_HOUR=300"; echo "MAX_PER_WINDOW=30"; } > "$VM_ENV"
fi

gcloud config set project "$PROJECT" >/dev/null
gcloud services enable compute.googleapis.com

gcloud compute instances describe "$NAME" --zone "$ZONE" >/dev/null 2>&1 || \
gcloud compute instances create "$NAME" --zone "$ZONE" --machine-type e2-micro \
  --boot-disk-size 30GB --boot-disk-type pd-standard \
  --image-family debian-12 --image-project debian-cloud --tags nightwatch \
  --termination-time "$DELETE_AT" --instance-termination-action DELETE \
  --metadata startup-script='#!/bin/bash
set -e
if ! command -v docker >/dev/null; then
  apt-get update -y && apt-get install -y docker.io docker-compose git
  systemctl enable --now docker
fi
if ! swapon --show | grep -q swapfile; then   # 1 GB of RAM is tight for the app plus Postgres
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo "/swapfile none swap sw 0 0" >> /etc/fstab
fi
touch /var/lib/nightwatch-ready'

echo "waiting for the VM to finish installing Docker..."
until gcloud compute ssh "$NAME" --zone "$ZONE" --command "test -f /var/lib/nightwatch-ready" >/dev/null 2>&1; do sleep 10; done

gcloud compute ssh "$NAME" --zone "$ZONE" --command "sudo rm -rf /opt/nightwatch && sudo git clone --depth 1 $REPO /opt/nightwatch && sudo chown -R \$USER /opt/nightwatch"
gcloud compute scp "$VM_ENV" "$NAME:/opt/nightwatch/.env" --zone "$ZONE"
gcloud compute ssh "$NAME" --zone "$ZONE" --command "cd /opt/nightwatch && sudo docker-compose -f docker-compose.prod.yml --profile tunnel --env-file .env up -d --build"

echo "waiting for the https address..."
for _ in $(seq 1 30); do
  URL="$(gcloud compute ssh "$NAME" --zone "$ZONE" --command "sudo docker logs nightwatch_tunnel_1 2>&1 | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1" 2>/dev/null || true)"
  [ -n "$URL" ] && break
  sleep 5
done
echo "live at ${URL:-<not ready: run 'sudo docker logs nightwatch_tunnel_1' on the VM>}"
echo "the VM and its disk delete themselves at $DELETE_AT (UTC)"
