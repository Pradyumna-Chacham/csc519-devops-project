#!/usr/bin/env bash
# Register the course VM as a self-hosted GitHub Actions runner for this repo.
# NCSU's GitHub Enterprise disables GitHub-hosted runners, so CI only runs on self-hosted ones.
#
# 1. On your laptop (repo admin), create a short-lived registration token:
#      gh api -X POST repos/pchacha2_ncstate/csc519-devops-project/actions/runners/registration-token --jq .token
# 2. On the VM (ssh UNITY_ID@csc519-NNN-host.csc.ncsu.edu, VPN if off campus):
#      RUNNER_TOKEN=<token> bash scripts/setup-runner.sh
#
# Staging: RUNNER_DIR=~/actions-runner-docsqa RUNNER_NAME=... RUNNER_LABELS=staging bash scripts/setup-runner.sh
# Installs into ~/actions-runner. With passwordless sudo it runs as a systemd service. Course VM
# accounts have no sudo, so otherwise it starts in the background and an @reboot cron entry
# restarts it after a reboot. The user must be able to run docker (CI starts a Qdrant container).
set -euo pipefail

: "${RUNNER_TOKEN:?set RUNNER_TOKEN (see step 1 above)}"
REPO_URL="https://github.com/pchacha2_ncstate/csc519-devops-project"
VERSION="2.338.2"
SHA256="baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40"
DIR="${RUNNER_DIR:-$HOME/actions-runner}"
NAME="${RUNNER_NAME:-$(hostname -s)-docsqa}"
LABELS="${RUNNER_LABELS:-docsqa}"

docker info >/dev/null 2>&1 || { echo "docker not usable by $(whoami); add the user to the docker group" >&2; exit 1; }

mkdir -p "$DIR" && cd "$DIR"
TARBALL="actions-runner-linux-x64-${VERSION}.tar.gz"
if [[ ! -x ./config.sh ]]; then
  curl -fsSL -o "$TARBALL" \
    "https://github.com/actions/runner/releases/download/v${VERSION}/${TARBALL}"
  echo "${SHA256}  ${TARBALL}" | sha256sum -c -
  tar xzf "$TARBALL" && rm "$TARBALL"
fi

./config.sh --unattended --replace --url "$REPO_URL" --token "$RUNNER_TOKEN" \
  --name "$NAME" --labels "$LABELS" --work _work

# actions/setup-python writes to /opt/hostedtoolcache by default, which needs root.
mkdir -p "$DIR/_work/_tool"
grep -q '^AGENT_TOOLSDIRECTORY=' .env 2>/dev/null ||
  echo "AGENT_TOOLSDIRECTORY=$DIR/_work/_tool" >> .env

if sudo -n true 2>/dev/null; then
  sudo ./svc.sh install "$(whoami)"
  sudo ./svc.sh start
  sudo ./svc.sh status | head -5
else
  if ! pgrep -f "$DIR/bin/Runner.Listener" >/dev/null; then
    setsid nohup "$DIR/run.sh" >> "$DIR/runner.log" 2>&1 < /dev/null &
    disown
  fi
  CRON="@reboot cd $DIR && nohup ./run.sh >> runner.log 2>&1 < /dev/null &"
  { crontab -l 2>/dev/null | grep -vF "cd $DIR &&" || true; echo "$CRON"; } | crontab -
  sleep 5
  tail -3 "$DIR/runner.log"
  echo "Runner started in the background (log: $DIR/runner.log); cron restarts it on reboot."
fi
