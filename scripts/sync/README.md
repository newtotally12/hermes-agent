# Two-instance Hermes state sync

`github` is the GitHub Actions runner. `aria` is the always-on VPS home `~/.hermes`. Both publish encrypted snapshots to the private repo `newtotally12/hermes-state`.

Synced content: `memories/`, `skills/`, `cron/`, `sessions/`, `state.db`, `SOUL.md`, and `course/`. `config.yaml`, `.env`, and `auth.json` are not synced. Memory is copied into the system prompt once per session, so a merged memory applies on the next session. Skills are cached until the next load or `/reload skills`.

## Encryption

Each instance has its own `age` keypair. Every snapshot is encrypted to every public key in `recipients.txt` on the state repo `main` branch. The runner private key is the Actions secret `STATE_AGE_KEY`. The runner public key already generated for this setup is:

```
age1lcwex2ghj4pc2qsgf8cf5pkpxhhj9m5yl743k04xj2a7vvsytsys5lh6lr
```

The runner reaches the private repo with the Actions secret `STATE_REPO_TOKEN` (contents read/write on `hermes-state` only). The VPS uses an SSH deploy key created by the installer.

Snapshots are a zstd-compressed tar, then age-encrypted. A snapshot larger than 95 MB fails instead of hitting GitHub's 100 MB file limit. The `state` branch is rewritten as a single orphan commit so old snapshots do not accumulate.

## One-time setup

1. On `hermes-state` `main`, create `recipients.txt` containing the runner public key above, one key per line.
2. Add repository secrets `STATE_REPO_TOKEN` and `STATE_AGE_KEY` on `newtotally12/hermes-agent`.
3. On the VPS, as the `ubuntu` user that owns `~/.hermes`, run:

```bash
curl -fsSL https://raw.githubusercontent.com/newtotally12/hermes-agent/main/scripts/sync/install_vps.sh | bash
```

4. The installer prints `HERMES_SYNC_AGE_PUBLIC_KEY` and `HERMES_SYNC_DEPLOY_PUBLIC_KEY`. Add the age key to `recipients.txt`. Add the deploy key to `newtotally12/hermes-state` with write access.
5. If the user timer does not run while logged out: `sudo loginctl enable-linger ubuntu`.

The VPS cycle runs every 10 minutes and shortly after boot. It runs the script copies under `~/.hermes-sync/app` and does not download updates from `main`. After a sync script fix, rerun the install command above. A cycle with no remote or local change exits after `git ls-remote` and a local mtime check, without decrypting or packing. Until the deploy key works, the cycle exits without changing the home. Gateway restart after a memory or skill merge is on by default and happens only when `/api/status` reports idle. The port comes from `webapp.port` in `config.yaml`. Set `HERMES_SYNC_RESTART=off` to disable restart. If status cannot be read, files are still merged and the gateway is left running.

## Runner

The runner syncs after artifact restore and configuration, before the container starts. It syncs again every 15 minutes and once more at shutdown, before the artifact backup. Artifact backups stay in place as a secondary copy.

## Legacy imports

`hermes-state` `main` already contains `imports/legacy-2027-01-01.tar.gz.age`, encrypted to the runner recipient. The next runner start merges that import once and records the id in `snapshots/github.json` as `processed_imports`. The VPS skips an import it cannot decrypt, and also skips an import another instance has already recorded. The runner import may add missing `.env` keys. The VPS import does not write credentials or config. The import blob is fetched with a partial clone, only when that import still needs processing.

See `add_recipient_and_reencrypt.md` when adding another recipient.
