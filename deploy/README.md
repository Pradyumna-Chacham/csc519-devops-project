# Staging stack

Docker Compose stack for the staging VM: Qdrant, the stable API, an optional canary API,
an nginx proxy that splits traffic between them, Prometheus and Grafana. Run every command
from the repo root. Copy `deploy/.env.example` to `deploy/.env` first and fill it in.

## First run

```
deploy/proxy/set-weights.sh 100 0
docker compose -f deploy/docker-compose.staging.yml --profile tools run --rm ingest
docker compose -f deploy/docker-compose.staging.yml up -d
```

The ingest step builds the Qdrant index once (slow the first time, cached after). The app is
served on port 3000 through the proxy.

## Canary release

```
python3 deploy/canary.py --tag <image tag>
```

Needs only `python3` on the VM. Test traffic is a built-in list of questions at 0.2
req/s (the 2 vCPU VM needs about 3.3s per query); `--questions FILE` takes your own JSONL
with a `question` field.

The script starts the canary, waits until it is healthy, then moves traffic to it in
steps (`--steps 25,50,100`, `--step-seconds 180` each). It sends light traffic through the
proxy and queries Prometheus at the end of each step. If every step passes, the tag becomes
`STABLE_TAG` in `deploy/.env`, `app-stable` is recreated on it, and the canary is removed.
Exit code 0 means promoted, 1 rolled back, 2 setup error.

Gates (all must hold, over the step window; limits are CLI options):

- the canary is up in Prometheus;
- at least `--min-requests` (5) canary requests, because no data is not a pass;
- 5xx error rate at most `--max-error-rate` (0.02), not counting load shedding;
- LLM fallbacks at most `--max-fallback-rate` (0.2) of canary requests;
- answers without a citation at most `--max-uncited-rate` (0.25) of canary requests
  (abstentions do not count);
- canary p95 latency at most the stable p95 of the same window plus `--max-extra-latency`
  (2s); with no stable data the limit is `--max-p95` (6s).

On a failed gate the script first points all traffic back to stable
(`set-weights.sh 100 0`), then removes the canary. Do it in this order by hand too: a proxy
restart with a weighted but dead canary would otherwise take stable down. `set-weights.sh`
rewrites the nginx upstream and reloads the proxy; `resolve` lets nginx start even when the
canary container does not exist.

To demo a bad canary, add `--fault-error-rate 0.3` or `--fault-latency-ms 3000`. The summary
prints the failed gate, its value against the limit, the time to detect and the share of test
requests the canary served.

## Prometheus and Grafana

Grafana is served by the proxy at `http://<vm>:3000/grafana/`, on campus or through the VPN.
Sign-up and anonymous access are off. Prometheus stays on localhost, so query it from
Grafana's Explore page.

To give a teammate a login, sign in as admin, open Administration > Users > New user, and set
the role to Editor (Editors can use Explore). Share the password privately, never in the repo.

The "Release health" dashboard compares stable and canary by the `variant` label.

For admin access to both, open an SSH tunnel:

```
ssh -L 9090:localhost:9090 -L 3001:localhost:3001 <user>@<vm>
```

Then open http://localhost:9090 (Prometheus) and http://localhost:3001/grafana/ (Grafana, user
`admin`, password from `GRAFANA_ADMIN_PASSWORD`).

## Memory budget

The VM has 3.8 GB of RAM plus 4 GB of swap. Limits: each API container 1.2 GB (823 MiB idle,
about 1.1 GB under load), Prometheus 256 MB, Grafana 256 MB,
proxy 64 MB, leaving the rest for Qdrant and the OS. Stable plus canary together is tight, so
do not run CI builds on the same VM during a canary.

## Releases

A push to the `release` branch starts the Release workflow (`.github/workflows/release.yml`).
It runs `scripts/release.sh <sha>` on the staging VM, which does this:

1. Runs the Ansible playbook with the current stable tag, so config, secrets and the stack are
   up to date without changing what stable runs. The very first deploy starts stable on the new
   tag directly.
2. Builds `docsqa:<sha>` and runs `deploy/canary.py`. A failed gate rolls back, the script exits
   1 and stable is untouched.
3. After a promotion, runs the eval gate over HTTP against the stack from inside the new image.
   If it fails, `STABLE_TAG` is set back to the previous tag and the script exits 1.

The release copies `deploy/` from the new commit before the canary runs. Changes to the compose
file, the nginx config, the Prometheus config or `canary.py` take effect for stable right away
and are not checked by the canary. Only application changes (the image) go through the canary.

The eval table is added to the job summary. Releases never run at the same time and a running
one is not cancelled.

To demo a bad release, open Actions, choose Release, Run workflow, and fill in
`fault_error_rate` (for example 0.3) or `fault_latency_ms` (for example 3000). The canary is
rolled back and the run fails.

### Switching the answer engine

A change of answer engine is a config change, so it does not go through the canary. If stable
runs an image built before the new engine existed, `scripts/release.sh` stops with exit code 2
and changes nothing. Do the switch once by hand on the staging VM, from an up to date checkout:

```
cd infra/ansible
ansible-playbook staging.yml -e release_tag=$(git rev-parse HEAD)
```

Export `GRAFANA_ADMIN_PASSWORD`, `ADMIN_TOKEN` and `LLM_API_KEY` in the shell first; the
playbook reads the secrets from the environment.

After that, the normal release works again.

### Registering the staging runner

The release has to run on the machine that hosts staging, and NC State's GitHub has no
GitHub-hosted runners. So the Release workflow runs on a self-hosted runner on the staging VM
with the label `staging`. The CI runner keeps the label `docsqa`, so the two never pick up each
other's jobs.

Step 1, for the repo owner (only an admin can do this, nothing else needs to change). Create a
registration token in one of two ways:

- On GitHub, go to Settings, Actions, Runners, New self-hosted runner, Linux x64. Copy only the
  value after `--token` in the `./config.sh` command shown. Do not run the other commands on
  that page.
- Or with the GitHub CLI:
  `gh api -X POST repos/<owner>/<repo>/actions/runners/registration-token --jq .token`

The token is valid for one hour and only for registering a runner. Send it privately to whoever
sets up staging. Do not paste it in an issue, a PR or a commit.

Step 2, on the staging VM (use the VPN if you are off campus), within the hour, from a checkout
of the repo:

```
RUNNER_DIR=~/actions-runner-docsqa RUNNER_NAME=<vm>-staging RUNNER_LABELS=staging RUNNER_TOKEN=<token> bash scripts/setup-runner.sh
```

Use a separate `RUNNER_DIR` so it does not clash with any other runner on the VM. The script
starts the runner in the background and adds an `@reboot` cron entry that restarts it after a
reboot. (If the account has passwordless sudo, it installs a systemd service instead.)

Step 3, check. Settings, Actions, Runners should show the new runner as Idle with the labels
`self-hosted`, `linux` and `staging`. Then a push to `release`, or Run workflow on the Release
workflow in the Actions tab, starts a release.

To remove the runner later, the owner can delete it from the same Runners page. On the VM, run
`./config.sh remove --token <removal-token>` in the runner folder.

The staging secrets come from the repository's GitHub Actions secrets (GRAFANA_ADMIN_PASSWORD, ADMIN_TOKEN, GEMINI_API_KEY).
