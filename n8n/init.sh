#!/bin/sh
# Loads the hub's token and the workflows into n8n and publishes them. Running it again is safe.
set -eu

umask 077
file=$(mktemp)
trap 'rm -f "$file"' EXIT
node -e 'process.stdout.write(JSON.stringify([{id: "oshHubToken00001", name: "Hub token", type: "httpHeaderAuth",
  data: {name: "Authorization", value: "Bearer " + process.env.HUB_TOKEN}}]))' > "$file"
n8n import:credentials --input="$file"
rm -f "$file"

n8n import:workflow --separate --input=/workflows
for id in oshDlqReplay0001 oshNightlyDrft01 oshBackfill00001; do
  n8n publish:workflow --id="$id"
done
