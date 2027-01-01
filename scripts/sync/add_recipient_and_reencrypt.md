# Add a recipient and re-encrypt snapshots

Snapshots are encrypted to every key in `recipients.txt`. A new instance can decrypt old snapshots only after those snapshots are published again.

1. Generate or collect the new `age1...` public key. Do not copy private keys between machines.
2. Append the public key as a new line in `recipients.txt` on `newtotally12/hermes-state` `main`.
3. Wait for the next sync on each existing instance, or start one manually:
   - Runner: the next `hermes-runner` start publishes `snapshots/github.tar.age` to every current recipient.
   - VPS: `~/.hermes-sync/app/scripts/sync/vps_cycle.sh`
4. Confirm `snapshots/github.json` and `snapshots/aria.json` on the `state` branch have fresh `created_at` values.
5. Only then start the new instance. Its first sync decrypts the republished snapshots.

Removing a recipient stops future snapshots from being readable by that key. It does not erase copies that instance already decrypted.
