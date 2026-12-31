#!/usr/bin/env bash
# Deploy to Google Cloud Run as a public MCP endpoint (https://<service-url>/mcp).
#
#   PROJECT=my-gcp-project ./deploy.sh
#
# The first time, set USERNAME_FILE and PASSWORD_FILE to files with the NJ Transit developer
# login. Setting them later replaces it. See "Deployment" in DEVELOPMENT.md.
set -euo pipefail
cd "$(dirname "$0")"

PROJECT="${PROJECT:?set PROJECT to your GCP project id}"
REGION="${REGION:-us-east4}"
SERVICE="${SERVICE:-njtransit-mcp}"
BUCKET="${BUCKET:-${PROJECT}-${SERVICE}-cache}"
JOB="${JOB:-${SERVICE}-refresh}"
REFRESH_SCHEDULE="${REFRESH_SCHEDULE:-17 4 * * *}"  # every morning, before most service
DAILY_REQUESTS="${DAILY_REQUESTS:-35000}"  # of the login's 40,000; the rest is for development
SA="$SERVICE@$PROJECT.iam.gserviceaccount.com"
at=(--project "$PROJECT")

gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  cloudscheduler.googleapis.com secretmanager.googleapis.com "${at[@]}"

if ! gcloud iam service-accounts describe "$SA" "${at[@]}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$SERVICE" "${at[@]}" --display-name "NJ Transit MCP server"
  sleep 15  # until other services know about it
fi

if ! gcloud storage buckets describe "gs://$BUCKET" "${at[@]}" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://$BUCKET" "${at[@]}" --location "$REGION" \
    --uniform-bucket-level-access --public-access-prevention
fi
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member "serviceAccount:$SA" --role roles/storage.objectUser >/dev/null

# secret NAME FILE: keep FILE's contents, without a line end, as a secret the server can read.
secret() {
  if ! gcloud secrets describe "$1" "${at[@]}" >/dev/null 2>&1; then
    [ -n "$2" ] || { echo "Set USERNAME_FILE and PASSWORD_FILE the first time." >&2; exit 1; }
    gcloud secrets create "$1" "${at[@]}" --replication-policy automatic
  fi
  if [ -n "$2" ]; then
    tr -d '\r\n' < "$2" | gcloud secrets versions add "$1" "${at[@]}" --data-file=- >/dev/null
  fi
  gcloud secrets add-iam-policy-binding "$1" "${at[@]}" \
    --member "serviceAccount:$SA" --role roles/secretmanager.secretAccessor >/dev/null
}
secret "$SERVICE-username" "${USERNAME_FILE:-}"
secret "$SERVICE-password" "${PASSWORD_FILE:-}"

volume=(--add-volume "name=cache,type=cloud-storage,bucket=$BUCKET" --add-volume-mount "volume=cache,mount-path=/data")

# One instance: it handles many requests at once, and shares NJ Transit's answers between them.
gcloud run deploy "$SERVICE" "${at[@]}" --region "$REGION" --source . --quiet \
  --allow-unauthenticated --service-account "$SA" \
  --min-instances 0 --max-instances 1 --concurrency 80 \
  --cpu 1 --memory 1Gi --timeout 60 --execution-environment gen2 --cpu-boost \
  --set-env-vars "NJTRANSIT_GTFS_MAX_AGE_HOURS=48,NJTRANSIT_SHARED_COUNTS=/data/requests,NJTRANSIT_DAILY_REQUESTS=$DAILY_REQUESTS" \
  --set-secrets "NJTRANSIT_USERNAME=$SERVICE-username:latest,NJTRANSIT_PASSWORD=$SERVICE-password:latest" \
  "${volume[@]}"

# The job that looks for new timetables runs the image just deployed. It needs no login.
IMAGE="$(gcloud run services describe "$SERVICE" "${at[@]}" --region "$REGION" \
  --format 'value(spec.template.spec.containers[0].image)')"
gcloud run jobs deploy "$JOB" "${at[@]}" --region "$REGION" --image "$IMAGE" --service-account "$SA" \
  --command njtransit-mcp --args=--refresh-feeds \
  --cpu 1 --memory 1Gi --task-timeout 20m --max-retries 1 --execution-environment gen2 \
  "${volume[@]}"

gcloud run jobs add-iam-policy-binding "$JOB" "${at[@]}" --region "$REGION" \
  --member "serviceAccount:$SA" --role roles/run.invoker >/dev/null
schedule=("${at[@]}" --location "$REGION" --schedule "$REFRESH_SCHEDULE" --time-zone America/New_York
  --uri "https://run.googleapis.com/v2/projects/$PROJECT/locations/$REGION/jobs/$JOB:run"
  --http-method POST --oauth-service-account-email "$SA")
if gcloud scheduler jobs describe "$JOB" "${at[@]}" --location "$REGION" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "$JOB" "${schedule[@]}" >/dev/null
else
  gcloud scheduler jobs create http "$JOB" "${schedule[@]}" >/dev/null
fi

echo "MCP endpoint: $(gcloud run services describe "$SERVICE" "${at[@]}" --region "$REGION" --format 'value(status.url)')/mcp"
