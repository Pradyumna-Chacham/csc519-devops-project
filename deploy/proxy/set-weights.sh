#!/usr/bin/env bash
# Usage: deploy/proxy/set-weights.sh STABLE CANARY   (percent of traffic, e.g. 90 10)
# Writes the nginx upstream and reloads the proxy. A weight of 0 leaves that app out, and
# "resolve" looks names up at runtime, so nginx still starts when the canary is not running.
set -euo pipefail

stable=${1:?usage: set-weights.sh STABLE CANARY}
canary=${2:?usage: set-weights.sh STABLE CANARY}
for w in "$stable" "$canary"; do
  [[ $w =~ ^[0-9]+$ ]] && ((w <= 100)) || { echo "weights must be integers 0-100" >&2; exit 1; }
done
((stable + canary > 0)) || { echo "at least one weight must be above 0" >&2; exit 1; }

dir=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$dir/live"
{
  echo "upstream docsqa {"
  echo "    zone docsqa 64k;"  # "resolve" needs a shared zone
  if ((stable > 0)); then echo "    server app-stable:8000 weight=$stable resolve;"; fi
  if ((canary > 0)); then echo "    server app-canary:8000 weight=$canary resolve;"; fi
  echo "}"
} > "$dir/live/upstream.conf.tmp"
mv "$dir/live/upstream.conf.tmp" "$dir/live/upstream.conf"  # nginx never sees a partial file

compose=(docker compose -f "$dir/../docker-compose.staging.yml")
# a failing compose command (for example a missing .env) stops the script with its error
running=$("${compose[@]}" ps -q proxy)
if [ -n "$running" ]; then
  "${compose[@]}" exec -T proxy nginx -s reload
else
  echo "proxy not running: upstream written, reload skipped" >&2
fi
