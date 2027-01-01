/**
 * Upload one file as a GitHub Actions artifact from a running job step.
 * Uses the Actions runtime token already present in the step environment.
 * Never prints tokens or backup contents.
 *
 * A workflow run may hold only one artifact of a given name, and a job may
 * create at most 10 artifacts. Periodic backups therefore replace this run's
 * previous artifact of the same name before uploading the new snapshot.
 */

import path from "node:path";
import { DefaultArtifactClient } from "@actions/artifact";

function arg(name, fallback = "") {
  const index = process.argv.indexOf(name);
  if (index === -1 || index + 1 >= process.argv.length) return fallback;
  return process.argv[index + 1];
}

const file = arg("--file");
const name = arg("--name", "hermes-state-backup");
const retentionDays = Number(arg("--retention-days", "90"));
const replace = process.argv.includes("--replace");

if (!file) {
  console.error("Usage: node upload_artifact.mjs --file <path> [--name hermes-state-backup] [--replace]");
  process.exit(1);
}
if (!process.env.ACTIONS_RUNTIME_TOKEN || !process.env.ACTIONS_RESULTS_URL) {
  console.error("[artifact] Actions runtime is unavailable; cannot upload mid-job.");
  process.exit(1);
}

const client = new DefaultArtifactClient();
const absolute = path.resolve(file);
const root = path.dirname(absolute);

if (replace) {
  try {
    const deleted = await client.deleteArtifact(name);
    console.log(`[artifact] Replaced previous ${name} id=${deleted.id}`);
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    if (!/not found/i.test(message)) {
      console.error(`[artifact] Could not replace existing ${name}: ${message}`);
      process.exit(1);
    }
  }
}

const uploaded = await client.uploadArtifact(name, [absolute], root, {
  retentionDays: Number.isFinite(retentionDays) ? retentionDays : 90,
});
console.log(`[artifact] Uploaded ${name} id=${uploaded.id} bytes=${uploaded.size}`);
