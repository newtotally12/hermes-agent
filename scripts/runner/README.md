# On-Demand GitHub Actions Runner for Hermes Mobile

This directory contains the Runner-side components for `.github/workflows/hermes-runner.yml`:

- `tunnel-agent.mjs` — Connects outbound over `wss://<GATEWAY_URL>/_tunnel` using replay-proof HMAC-SHA256 authentication, monitors local `http://127.0.0.1:9120/api/status`, and transparently proxies HTTP, streaming responses, and bidirectional WebSockets (text + binary frames + subprotocols) to Hermes.
- `state_backup.py` — Consistent SQLite-online-backup snapshotter that excludes regenerable files (`logs/`, `cache/`, `tmp/`, `.venv/`, `node_modules/`, etc.) and packs essential Hermes state (`config.yaml`, `.env`, `state.db`, `memories/`, `skills/`, `cron/`, `webapp/`, `auth.json`).
- `crypto_aes_gcm.mjs` — Zero-dependency AES-256-GCM + scrypt authenticated encryption/decryption for backup archives.
- `configure_home.py` — Idempotent first-boot/restore setup for Webapp bind settings, OpenRouter/NVIDIA model defaults, provider keys in `.env`, and live `/models` lists written to `providers.openrouter.models` and `providers.nvidia.models` so the picker is not limited to Hermes's curated shortlist.
- `periodic_backup.py` — Every 30 minutes, snapshots the live Hermes home with the SQLite online backup API and replaces this run's `hermes-state-backup` artifact. The shutdown backup still runs last and stays newest.
- `import_legacy.py` — Merges a legacy export (`hermes-home/`, `credentials/`, `course/`) into a Hermes home, deduping skills, memories, cron jobs, and `state.db` rows.

## Required GitHub Repository Secrets (`Settings → Secrets and variables → Actions`)

| Secret | Required | Description |
|---|---|---|
| `GATEWAY_URL` | Yes | Fixed HTTPS URL from Bot-Hosting, e.g. `https://my-hermes.apps.bot-hosting.cloud` (no trailing slash). |
| `RUNNER_SHARED_SECRET` | Yes | Exact same random 32-byte hex secret configured on the Gateway. |
| `HERMES_BACKUP_KEY` | Yes | Strong passphrase (`openssl rand -hex 32`) used to AES-256-GCM encrypt/decrypt state backups. **Keep a copy safe!** |
| `HERMES_DASHBOARD_SESSION_TOKEN` | One auth method required | Recommended simplest mobile auth: random token (`openssl rand -base64 32`). Enter this in Hermes Mobile (**Session token**). |
| `HERMES_DASHBOARD_OAUTH_CLIENT_ID` | Optional alternative | Nous Portal OAuth client ID (`agent:...`) registered for `GATEWAY_URL`. |
| `HERMES_DASHBOARD_BASIC_AUTH_USERNAME` + `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH` | Optional alternative | Username + scrypt password hash for password login. |
| `OPENROUTER_API_KEY` | Needed for the default model | OpenRouter API key. Written to Hermes `.env` and forwarded into the container. When present and the model is still unset, the default chat model is OpenRouter `z-ai/glm-5.3`. |
| `NVIDIA_API_KEY` | Needed for the second provider | NVIDIA NIM API key for the built-in `nvidia` provider (`https://integrate.api.nvidia.com/v1`). When the fallback list is empty, Nemotron is added as a fallback. |
| `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `NOUS_API_KEY` | Optional | Additional model provider API key(s) forwarded into Hermes (never printed to logs). |
| `HERMES_PROVIDER_ENV` | Optional | Extra `.env` contents seeded only when the restored home has no `.env` yet. |

## Connecting Hermes Mobile

1. Open **Hermes Mobile** → **Connect to a Self-Hosted Server**.
2. Enter your fixed Gateway URL: `https://<your-alias>.apps.bot-hosting.cloud` (no port number).
3. If the Runner is offline, the Gateway automatically starts the GitHub Actions workflow (~35–60 seconds cold start). Tap **Connect** again once ready (or check `https://<your-alias>.apps.bot-hosting.cloud/_gateway/health` until `"state": "READY"`).
4. After 30 minutes of inactivity (or before GitHub's 6-hour limit), the Runner gracefully stops Hermes, encrypts and uploads your state backup, and shuts down automatically.

While a run is up, the runner also writes a fresh encrypted backup every 30 minutes. Restore always picks the newest non-expired `hermes-state-backup` artifact, and pruning keeps the newest 3. `.github/workflows/hermes-backup-refresh.yml` re-uploads that newest artifact about every 20 days so it does not reach the 90-day expiry. The refresh job skips itself when a Hermes runner is queued or in progress.

## Import a legacy Hermes export

The legacy tarball must contain `hermes-home/`, `credentials/`, and `course/` (`Academy`, `senpai-academy`). Inside the container those course directories are `/opt/data/course/Academy` and `/opt/data/course/senpai-academy`.

Build an importable encrypted backup from the legacy tarball and the current latest backup:

```bash
mkdir -p /tmp/hermes-import
# Download the newest hermes-state-backup artifact and extract hermes-state.enc into /tmp/hermes-import/
export HERMES_BACKUP_KEY='...'   # same key the runner uses; do not echo it
python3 scripts/runner/import_legacy.py pack \
  --legacy /path/to/legacy.tar.gz \
  --base-backup /tmp/hermes-import/hermes-state.enc \
  --home /tmp/hermes-import/home \
  --out /tmp/hermes-import/imported-hermes-state.enc
```

`pack` restores the current backup, merges the legacy tree, and encrypts the result with `state_backup.py`. Skills are matched by directory name or `SKILL.md` `name`. Identical skills are skipped. The same name with different content keeps the newer version or mtime and does not create a `-copy` directory. Memory entries, cron jobs, and `state.db` rows are merged the same way. The command prints added / skipped-identical / conflicts-resolved counts.

Publish the encrypted file with a short-lived HTTPS URL, then run **Hermes Legacy Import** (`hermes-import.yml`) with that URL. The workflow checks that the file decrypts with `HERMES_BACKUP_KEY` and uploads it as the newest `hermes-state-backup` artifact. Do this while the Hermes runner is stopped.
