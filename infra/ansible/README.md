# Ansible

Provisions the staging stack from `deploy/` in one command. It runs on the staging VM itself
(`connection: local`, no `become`), so it needs no root: Docker, Compose and rsync must already be
installed and usable by the user, and `preflight` fails with a clear message if they are not.

## Install

Only `ansible-core` is needed (no Galaxy collections). The course VM has no pip or `venv`
support, so bootstrap it in your home directory:

```
python3 -m venv --without-pip ~/.ansible-venv
curl -fsSL https://bootstrap.pypa.io/get-pip.py | ~/.ansible-venv/bin/python
~/.ansible-venv/bin/pip install "ansible-core==2.18.*"
```

## Run

From a checkout of the repo on the VM:

```
cd infra/ansible
~/.ansible-venv/bin/ansible-playbook staging.yml -e release_tag=<sha>
```

Secrets are read from environment variables and written to `deploy/.env` (mode 0600).
See Secrets below.

| Variable | Default | Meaning |
|---|---|---|
| `release_tag` | none, required | Image tag `docsqa:<tag>` and the release label |
| `llm_provider` | `gemini` if the `LLM_API_KEY` secret is set, else `extractive` | `extractive`, `gemini` or `mistral` |
| `stack_dir` | `~/docsqa-staging` | Where the stack, data and `.env` live |
| `src_dir` | two levels above this folder | Repo checkout to build and copy from |

The stack lives in `stack_dir` (compose project `docsqa-staging`), not in the checkout, so it
keeps running when the checkout changes. Running the playbook again with the same tag reports
no changes. Manage it by hand with
`docker compose -f ~/docsqa-staging/deploy/docker-compose.staging.yml ...`.

To provision another host, edit `inventory.ini`; the roles do not assume which machine they run on.

## Secrets

There are three secrets, kept as GitHub Actions secrets: `GRAFANA_ADMIN_PASSWORD`, `ADMIN_TOKEN`
and `GEMINI_API_KEY`. The Release and Chaos workflows pass them to the playbook as environment
variables (`LLM_API_KEY` comes from `GEMINI_API_KEY`). `group_vars/staging/vars.yml` reads them
with `lookup('env', ...)`, and the playbook writes `deploy/.env` with mode 0600 and `no_log`.
The playbook stops before changing anything if the Grafana password or the admin token is
missing. Without the Gemini key, staging answers in extractive mode. The Release workflow sets
`EXPECT_LLM_PROVIDER=gemini`, so `scripts/release.sh` stops with exit code 2 before the
playbook runs (it asks Ansible which engine the playbook would configure) instead of releasing
extractive answers by mistake, and staging stays as it was. The job summary always shows the
engine. `scripts/release.sh` also stops, changing nothing, when the current stable image cannot
run the configured engine, and prints the one-time switch command (see `deploy/README.md`).

- **Rotate:** `gh secret set NAME`, then run a release. The Grafana password is also reset in the
  running container.
- **Add a secret:** `gh secret set NAME`, pass it in the `env` of the workflow steps, read it in
  `vars.yml` with `lookup('env', ...)`, then use it in `roles/stack/templates/env.j2`.
- **By hand:** export the three variables in the shell first (`GRAFANA_ADMIN_PASSWORD`,
  `ADMIN_TOKEN`, `LLM_API_KEY`), then run the playbook. Never put the values on the command line.

GitHub secrets cannot be read back. The current values are also in `deploy/.env` on the VM.

CI runs gitleaks on the full git history of every PR to catch secrets committed in plain text.
