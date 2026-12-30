#!/usr/bin/env bash
# Release a commit to the staging stack: playbook -> canary -> eval gate -> revert on failure.
# Run from a repo checkout on the staging VM (the release workflow does this).
#
#   scripts/release.sh <release_tag>      # the commit sha
#
# Optional, to demo a bad canary: CANARY_FAULT_ERROR_RATE, CANARY_FAULT_LATENCY_MS.
# EXPECT_LLM_PROVIDER (the release workflow sets gemini): stop before the playbook changes
# anything if it would configure another answer engine, for example because the key is missing.
# It also stops (exit 2, nothing changed) if the current stable image cannot run that engine.
# Other env: STACK_DIR (default ~/docsqa-staging), ANSIBLE_PLAYBOOK (default ansible-playbook).
# Exit code: 0 released, 1 rolled back (canary or eval), 2 setup error (from canary.py).
set -euo pipefail

TAG="${1:?usage: scripts/release.sh <release_tag>}"
STACK="${STACK_DIR:-$HOME/docsqa-staging}"
ENV_FILE="$STACK/deploy/.env"
COMPOSE=(docker compose -f "$STACK/deploy/docker-compose.staging.yml")
REPO="$(cd "$(dirname "$0")/.." && pwd)"

playbook() {
  # config, secrets and the stack are always brought up to date; release_tag sets what stable runs
  (cd "$REPO/infra/ansible" && "${ANSIBLE_PLAYBOOK:-ansible-playbook}" staging.yml -e "release_tag=$1")
}

env_value() {
  grep -m1 "^$1=" "$ENV_FILE" | cut -d= -f2-
}

wait_healthy() {
  # docker's own health check, the same one compose uses for depends_on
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

eval_summary() {
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    { echo "### Eval"; cat "$report"; } >> "$GITHUB_STEP_SUMMARY"
  fi
}

planned_provider() {
  # the LLM_PROVIDER the playbook would write, read from the same vars (and secrets) it uses;
  # prints only the engine name, never the key
  local ansible out
  ansible="$(dirname "$(command -v "${ANSIBLE_PLAYBOOK:-ansible-playbook}")")/ansible"
  # Ansible's own output is not printed on a failure, since a template error could quote config
  if ! out="$(cd "$REPO/infra/ansible" && "$ansible" staging -m ansible.builtin.debug \
      -a 'msg=engine={{ llm_provider }}' 2>&1)"; then
    echo "could not ask Ansible which answer engine the playbook would configure." >&2
    echo "To see why, run: cd infra/ansible && $ansible staging -m debug -a 'var=llm_provider'" >&2
    return 1
  fi
  grep -o 'engine=[a-z]*' <<< "$out" | head -1 | cut -d= -f2
}

check_stable_supports() {
  # an old stable image may not know the new engine, and recreating it would crash the app
  if [[ "$1" == extractive ]]; then
    return 0
  fi
  if docker run --rm -e LLM_PROVIDER="$1" "docsqa:$PREV" \
      python -c 'from docsqa.config import Settings; Settings()' >/dev/null 2>&1; then
    return 0
  fi
  echo "The current stable image docsqa:$PREV cannot run the $1 answer engine (it was built" >&2
  echo "before that engine existed), so this release would take stable down." >&2
  echo "Staging was not changed." >&2
  echo "One-time switch, on the staging VM from an up to date checkout:" >&2
  echo "  cd infra/ansible && ansible-playbook staging.yml -e release_tag=\$(git rev-parse HEAD)" >&2
  echo "That builds the new image and starts stable on it with the new engine, without a canary." >&2
  echo "Then run the release again." >&2
  return 1
}

check_provider() {
  # which engine stable and canary answer with; the eval uses the matching baseline
  provider="$(env_value LLM_PROVIDER || true)"
  provider="${provider:-extractive}"
  echo "== answer engine: $provider"
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    echo "**Answer engine:** $provider" >> "$GITHUB_STEP_SUMMARY"
  fi
  if [[ -n "${EXPECT_LLM_PROVIDER:-}" && "$provider" != "$EXPECT_LLM_PROVIDER" ]]; then
    echo "expected answer engine $EXPECT_LLM_PROVIDER, the playbook configured $provider" >&2
    echo "(is the LLM key set? see infra/ansible/README.md, Secrets)" >&2
    exit 2
  fi
}

if [[ -n "${EXPECT_LLM_PROVIDER:-}" ]]; then
  if ! planned="$(planned_provider)"; then
    echo "Staging was not changed." >&2
    exit 2
  fi
  if [[ "$planned" != "$EXPECT_LLM_PROVIDER" ]]; then
    echo "expected answer engine $EXPECT_LLM_PROVIDER, the playbook would configure '${planned}'" >&2
    echo "(is the LLM key set? see infra/ansible/README.md, Secrets). Staging was not changed." >&2
    exit 2
  fi
fi

PREV=""
if [[ -f "$ENV_FILE" ]]; then
  PREV="$(env_value STABLE_TAG)"
fi

if [[ -z "$PREV" ]]; then
  echo "== first deploy: stable starts on $TAG, nothing to canary against"
  playbook "$TAG"
  check_provider
else
  echo "== current stable is $PREV, releasing $TAG"
  if [[ -z "${planned:-}" ]] && ! planned="$(planned_provider)"; then
    echo "Staging was not changed." >&2
    exit 2
  fi
  check_stable_supports "$planned" || exit 2
  playbook "$PREV"
  check_provider
  if ! docker image inspect "docsqa:$TAG" >/dev/null 2>&1; then
    docker build -t "docsqa:$TAG" --build-arg GIT_SHA="$TAG" "$REPO"
  fi
  canary_args=(--tag "$TAG")
  [[ -n "${CANARY_FAULT_ERROR_RATE:-}" ]] && canary_args+=(--fault-error-rate "$CANARY_FAULT_ERROR_RATE")
  [[ -n "${CANARY_FAULT_LATENCY_MS:-}" ]] && canary_args+=(--fault-latency-ms "$CANARY_FAULT_LATENCY_MS")
  canary_out="$(mktemp)"
  # pipefail makes the pipeline status canary.py's (tee does not fail), so $? is its exit code
  code=0
  python3 "$STACK/deploy/canary.py" "${canary_args[@]}" | tee "$canary_out" || code=$?
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    { echo "### Canary"; echo '```'; cat "$canary_out"; echo '```'; } >> "$GITHUB_STEP_SUMMARY"
  fi
  rm -f "$canary_out"
  if [[ $code -ne 0 ]]; then
    # canary.py may have crashed before it moved traffic back, so do it again (both steps are idempotent)
    "$STACK/deploy/proxy/set-weights.sh" 100 0 \
      || echo "could not reset proxy weights, run: $STACK/deploy/proxy/set-weights.sh 100 0" >&2
    "${COMPOSE[@]}" --profile canary rm -sf app-canary \
      || echo "could not remove the canary, run: docker compose -f $STACK/deploy/docker-compose.staging.yml --profile canary rm -sf app-canary" >&2
    echo "== rolled back by canary, stable is still $PREV"
    exit "$code"
  fi
fi

# Eval from inside the new image on the stack's network: the host needs no Python packages.
echo "== staging eval for $TAG"
project="$(env_value COMPOSE_PROJECT_NAME || true)"
network="${project:-docsqa-staging}_default"
report="$(mktemp)"
trap 'rm -f "$report"' EXIT
gate_args=(--baseline eval/baseline.json)
if [[ "$provider" != extractive ]]; then
  gate_args=(--baseline eval/baseline-gemini.json --thresholds eval/thresholds-llm.yaml)
fi
if docker run --rm --network "$network" "docsqa:$TAG" python -m docsqa.evaluate \
    --url http://proxy:80 "${gate_args[@]}" --out /tmp/eval.json \
    --max-rpm "${EVAL_MAX_RPM:-12}" | tee "$report"; then
  eval_summary
  echo "== released $TAG"
  exit 0
fi
eval_summary

if [[ -z "$PREV" ]]; then
  echo "== eval failed on the first deploy, nothing to revert to"
  exit 1
fi
echo "== eval failed, reverting stable to $PREV"
sed -i "s/^STABLE_TAG=.*/STABLE_TAG=$PREV/" "$ENV_FILE"  # edits in place, the 0600 mode stays
# the shell env wins over .env, so make sure compose reads the file
env -u STABLE_TAG "${COMPOSE[@]}" up -d app-stable
wait_healthy app-stable
echo "== reverted after eval, stable is $PREV"
exit 1
