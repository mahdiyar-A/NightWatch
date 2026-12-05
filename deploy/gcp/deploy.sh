#!/usr/bin/env bash
# Deploy NightWatch to Google Cloud Run (always-on, single instance) with secrets from Secret Manager.
# Needs: gcloud logged in, a project with billing (the free-trial credit covers it), and a Postgres URL
# (Neon free tier works: use its *pooled* host and set DATABASE_POOLER=1 below; Cloud SQL works too).
# Secrets are read from your local .env and never printed. Usage:  deploy/gcp/deploy.sh <project-id> [region]
set -euo pipefail
PROJECT="${1:?usage: deploy.sh <project-id> [region]}"
REGION="${2:-us-central1}"
SERVICE="nightwatch"
set -a; [ -f .env ] && . ./.env; set +a
: "${DATABASE_URL:?put DATABASE_URL (your Postgres connection string) in .env}"

gcloud config set project "$PROJECT" >/dev/null
gcloud services enable run.googleapis.com secretmanager.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com

put_secret() {  # create or add a version without echoing the value
  local name="$1" value="$2"
  [ -z "$value" ] && return 0
  if gcloud secrets describe "$name" >/dev/null 2>&1; then
    printf %s "$value" | gcloud secrets versions add "$name" --data-file=- >/dev/null
  else
    printf %s "$value" | gcloud secrets create "$name" --data-file=- --replication-policy=automatic >/dev/null
  fi
}
# DEPLOY_MODE=demo (default): the public scripted demo, open, rate-limited, clearly labelled.
# DEPLOY_MODE=live: the real model fleet; an API key is then mandatory (the app refuses every call without it).
DEPLOY_MODE="${DEPLOY_MODE:-demo}"
if [ "$DEPLOY_MODE" = "live" ]; then
  : "${NIGHTWATCH_API_KEY:?live mode needs NIGHTWATCH_API_KEY in .env}"
  DEPLOY_MODELS_CONFIG="models.yaml"
else
  DEPLOY_MODELS_CONFIG=""
fi
put_secret nightwatch-database-url "$DATABASE_URL"
put_secret nightwatch-groq-key "${GROQ_API_KEY:-}"
put_secret nightwatch-gemini-key "${GEMINI_API_KEY:-}"
put_secret nightwatch-openrouter-key "${OPENROUTER_API_KEY:-}"
put_secret nightwatch-api-key "${NIGHTWATCH_API_KEY:-}"

SECRETS="DATABASE_URL=nightwatch-database-url:latest"
for pair in GROQ_API_KEY:nightwatch-groq-key GEMINI_API_KEY:nightwatch-gemini-key \
            OPENROUTER_API_KEY:nightwatch-openrouter-key NIGHTWATCH_API_KEY:nightwatch-api-key; do
  env_name="${pair%%:*}"; secret="${pair##*:}"
  if gcloud secrets describe "$secret" >/dev/null 2>&1; then SECRETS="$SECRETS,$env_name=$secret:latest"; fi
done

# --no-cpu-throttling + min/max 1: the investigation loops, heartbeat and sweeper keep running between requests.
# The runtime service account needs "Secret Manager Secret Accessor" on these secrets (the script grants it).
gcloud run deploy "$SERVICE" --source . --region "$REGION" --allow-unauthenticated \
  --min-instances 1 --max-instances 1 --no-cpu-throttling --cpu 1 --memory 1Gi --timeout 3600 --port 8080 \
  --set-env-vars "DATABASE_POOLER=${DATABASE_POOLER:-1},MODELS_CONFIG=${DEPLOY_MODELS_CONFIG},LLM_PROVIDER=fake,FIXTURES_DIR=/app/fixtures" \
  --set-secrets "$SECRETS"
gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)'
