#!/usr/bin/env bash
# Chaos runs against the canary (#13). Run on the staging VM from a repo checkout, like
# scripts/release.sh (the Chaos workflow does this):
#
#   scripts/chaos.sh                       # every scenario, about 1.5 hours
#   scripts/chaos.sh errors-30 crash       # some of them
#   CHAOS_DRY_RUN=1 scripts/chaos.sh       # print the plan, change nothing
#
# Each scenario releases a copy of the current stable image through scripts/release.sh with one
# fault, then records which gate caught it, how long that took and how many requests the bad
# version served. Runtime faults are set on the canary container only. "Bad image" faults are
# baked into the image with one ENV line, so they ship like a real regression and stay after
# promotion, which is the only way to reach the staging eval. Stable is put back on its
# original tag after every scenario.
#
# Output: reports/chaos/<scenario>.log, results.jsonl and results.md (CHAOS_OUT to change).
# Exit code: 0 every scenario ran, 2 setup error (the remaining scenarios are skipped).
set -uo pipefail

STACK="${STACK_DIR:-$HOME/docsqa-staging}"
ENV_FILE="$STACK/deploy/.env"
COMPOSE=(docker compose -f "$STACK/deploy/docker-compose.staging.yml")
REPO="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${CHAOS_OUT:-$REPO/reports/chaos}"
PROM="${PROM_URL:-http://127.0.0.1:9090}"
DRY="${CHAOS_DRY_RUN:-}"
ALL=(control errors-30 errors-5 latency-3s latency-8s crash drop-citations top-k-1
     llm-outage expensive)

# scenario -> fault settings and the gate expected to catch it
describe() {
  err="" lat="" image_env="" kill_canary="" needs_llm=""
  case "$1" in
    control)        expect="nothing: promoted, eval passes" ;;
    errors-30)      err=0.3; expect="canary error rate" ;;
    errors-5)       err=0.05; expect="canary error rate (limit 2%)" ;;
    latency-3s)     lat=3000; expect="canary p95 (stable + 2 s), may slip through" ;;
    latency-8s)     lat=8000; expect="canary p95" ;;
    crash)          kill_canary=1; expect="canary up or error rate" ;;
    drop-citations) image_env="FAULT_DROP_CITATIONS=true"; expect="canary missing citations" ;;
    top-k-1)        image_env="FAULT_TOP_K=1"; expect="staging eval: hit_at_5, mrr" ;;
    llm-outage)     image_env="LLM_BASE_URL=http://127.0.0.1:9/"; needs_llm=1
                    expect="canary LLM fallback rate" ;;
    expensive)      image_env="LLM_REASONING_EFFORT=high"; needs_llm=1
                    expect="staging eval: tokens per answer, or canary p95" ;;
    *) echo "unknown scenario: $1 (known: ${ALL[*]})" >&2; return 1 ;;
  esac
}

env_value() {
  grep -m1 "^$1=" "$ENV_FILE" | cut -d= -f2-
}

wait_healthy() {
  local cid status
  for _ in $(seq 100); do
    cid="$("${COMPOSE[@]}" ps -q "$1")"
    status="$([[ -n "$cid" ]] && docker inspect -f '{{.State.Health.Status}}' "$cid" || true)"
    [[ "$status" == healthy ]] && return 0
    sleep 3
  done
  echo "$1 not healthy after 300s" >&2
  return 1
}

restore_stable() {
  # a scenario that passed the canary was promoted; never leave a chaos image as stable
  [[ "$(env_value STABLE_TAG)" == "$1" ]] && return 0
  echo "== chaos: putting stable back on $1"
  sed -i "s/^STABLE_TAG=.*/STABLE_TAG=$1/" "$ENV_FILE"
  env -u STABLE_TAG "${COMPOSE[@]}" up -d app-stable && wait_healthy app-stable
}

served_by() {
  # requests answered by one release over the last N seconds, from Prometheus
  local q="sum(increase(docsqa_requests_total{release=\"$1\"}[${2}s]))"
  curl -sfG "$PROM/api/v1/query" --data-urlencode "query=$q" \
    | python3 -c 'import json,sys; r=json.load(sys.stdin)["data"]["result"]; print(round(float(r[0]["value"][1])) if r else 0)' \
    2>/dev/null || echo "?"
}

kill_canary_later() {
  # 60 s into the first canary step, kill the canary container (no restart policy)
  for _ in $(seq 900); do grep -q "step: canary at" "$1" && break; sleep 1; done
  sleep 60
  local cid
  cid="$("${COMPOSE[@]}" ps -q app-canary)"
  if [[ -n "$cid" ]] && docker kill "$cid" >/dev/null; then
    echo "$(date +%s) chaos: killed the canary container" >> "$1"
  fi
}

line_time() {
  # epoch of the first log line matching $2 (lines are prefixed with the epoch)
  grep -m1 -- "$2" "$1" | cut -d' ' -f1
}

run_scenario() {
  local name="$1" prev tag log start end code killer="" pid
  describe "$name" || return 2
  prev="$(env_value STABLE_TAG)"
  if [[ -z "$prev" ]]; then
    echo "setup error: no stable release yet, run a release first" >&2
    return 2
  fi
  if [[ -n "$needs_llm" && "$(env_value LLM_PROVIDER)" != gemini ]]; then
    echo "== chaos: skipping $name, staging does not answer with Gemini"
    [[ -z "$DRY" ]] && record "$name" "$expect" "-" "-" "-" "skipped (needs Gemini)" 0 0
    return 0
  fi
  tag="chaos-$name-${prev:0:7}"
  log="$OUT/$name.log"
  echo "== chaos: $name (stable $prev, candidate $tag, expected: $expect)"
  if [[ -n "$DRY" ]]; then
    echo "   faults: error_rate=${err:-0} latency_ms=${lat:-0} image_env=${image_env:--}" \
      "kill_canary=${kill_canary:-no}"
    return 0
  fi

  if [[ -n "$image_env" ]]; then
    printf 'FROM docsqa:%s\nENV %s\n' "$prev" "$image_env" \
      | docker build -q -t "docsqa:$tag" - >/dev/null || return 2
  else
    docker tag "docsqa:$prev" "docsqa:$tag" || return 2
  fi

  : > "$log"
  [[ -n "$kill_canary" ]] && { kill_canary_later "$log" & killer=$!; }
  start=$(date +%s)
  # release.sh writes its own job summary otherwise; the chaos table replaces it
  CANARY_FAULT_ERROR_RATE="$err" CANARY_FAULT_LATENCY_MS="$lat" GITHUB_STEP_SUMMARY="" \
    "$REPO/scripts/release.sh" "$tag" 2>&1 \
    | while IFS= read -r l; do echo "$(date +%s) $l"; done >> "$log"
  code=${PIPESTATUS[0]}
  end=$(date +%s)
  [[ -n "$killer" ]] && { kill "$killer" 2>/dev/null; wait "$killer" 2>/dev/null; }

  local caught detect served outcome result gate failed
  served="$(served_by "$tag" $((end - start + 60)))"
  result="$(grep -m1 ' result: ' "$log" | cut -d' ' -f3-)"
  gate="$(grep -m1 ' gate: ' "$log" | cut -d' ' -f3- | cut -d, -f1)"
  if [[ $code -eq 2 ]]; then
    caught="setup error"; detect="-"; outcome="error (see $name.log)"
  elif [[ "$result" == "rolled back"* ]]; then
    caught="canary: $gate"
    detect="$(grep -m1 ' time to detect: ' "$log" | sed -E 's/.*time to detect: ([0-9]+)s.*/\1/')"
    outcome="rolled back by the canary"
  elif grep -q "== reverted after eval" "$log"; then
    # a check can fail both its limit and its baseline row; name it once
    failed="$(grep -F '**FAIL**' "$log" | cut -d'|' -f2 | tr -d ' ' | awk '!seen[$0]++' \
      | paste -sd, -)"
    caught="staging eval: ${failed:-?}"
    detect=$(( $(line_time "$log" "== eval failed") - $(line_time "$log" "result: promoted") ))
    outcome="promoted, then reverted by the eval"
  elif grep -q "== released" "$log"; then
    caught="nothing"; detect="-"; outcome="released"
  else
    caught="unknown"; detect="-"; outcome="exit $code (see $name.log)"
  fi

  # the gate lines in the job log too, in case the log files are lost (artifact upload)
  grep -E ' (checks: |gate: |result: |time to detect: )|\*\*FAIL\*\*' "$log" | cut -d' ' -f2- \
    | sed 's/^/   /'
  restore_stable "$prev" || code=2
  docker image rm "docsqa:$tag" >/dev/null 2>&1 || true
  record "$name" "$expect" "$caught" "$detect" "$served" "$outcome" "$code" $((end - start))
  [[ $code -eq 2 ]] && return 2
  return 0
}

record() {
  python3 - "$@" >> "$OUT/results.jsonl" <<'PY'
import json, sys
keys = ["scenario", "expected", "caught_by", "detect_s", "bad_requests", "outcome",
        "exit_code", "duration_s"]
print(json.dumps(dict(zip(keys, sys.argv[1:]))))
PY
}

table() {
  python3 - "$OUT/results.jsonl" <<'PY'
import json, sys
rows = [json.loads(x) for x in open(sys.argv[1]) if x.strip()]
print("| Scenario | Expected | Caught by | Time to detect | Requests to the bad version | Outcome |")
print("|---|---|---|---|---|---|")
for r in rows:
    d = r["detect_s"]
    d = f"{d} s" if d not in ("-", "") else "-"
    print(f"| {r['scenario']} | {r['expected']} | {r['caught_by']} | {d} | "
          f"{r['bad_requests']} | {r['outcome']} |")
PY
}

scenarios=("$@")
[[ ${#scenarios[@]} -eq 0 ]] && scenarios=("${ALL[@]}")
for s in "${scenarios[@]}"; do describe "$s" >/dev/null || exit 2; done
[[ -f "$ENV_FILE" ]] || { echo "setup error: $ENV_FILE is missing" >&2; exit 2; }
mkdir -p "$OUT"
[[ -z "$DRY" ]] && : > "$OUT/results.jsonl"

status=0
for s in "${scenarios[@]}"; do
  if ! run_scenario "$s"; then
    echo "== chaos: setup error in $s, stopping" >&2
    status=2
    break
  fi
done
[[ -n "$DRY" ]] && exit 0

table > "$OUT/results.md"
cat "$OUT/results.md"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  { echo "### Chaos runs"; echo; cat "$OUT/results.md"; } >> "$GITHUB_STEP_SUMMARY"
fi
exit $status
