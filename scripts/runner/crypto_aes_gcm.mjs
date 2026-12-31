/**
 * Zero-dependency AES-256-GCM + scrypt authenticated encryption CLI for Hermes state backups.
 * Format: MAGIC("HMSB1", 5B) | SALT(16B) | IV(12B) | AUTH_TAG(16B) | CIPHERTEXT(...)
 */

import fs from "node:fs";
import crypto from "node:crypto";

const MAGIC = Buffer.from("HMSB1", "ascii");
const SALT_LEN = 16;
const IV_LEN = 12;
const TAG_LEN = 16;
const KEY_LEN = 32;

function deriveKey(passphrase, salt) {
  return crypto.scryptSync(passphrase, salt, KEY_LEN, { N: 16384, r: 8, p: 1 });
}

function encryptFile(inPath, outPath, passphrase) {
  const plaintext = fs.readFileSync(inPath);
  const salt = crypto.randomBytes(SALT_LEN);
  const iv = crypto.randomBytes(IV_LEN);
  const key = deriveKey(passphrase, salt);
  const cipher = crypto.createCipheriv("aes-256-gcm", key, iv);
  const ciphertext = Buffer.concat([cipher.update(plaintext), cipher.final()]);
  const tag = cipher.getAuthTag();
  fs.writeFileSync(outPath, Buffer.concat([MAGIC, salt, iv, tag, ciphertext]), { mode: 0o600 });
}

function decryptFile(inPath, outPath, passphrase) {
  const raw = fs.readFileSync(inPath);
  const minLen = MAGIC.length + SALT_LEN + IV_LEN + TAG_LEN;
  if (raw.length < minLen || !raw.subarray(0, MAGIC.length).equals(MAGIC)) {
    throw new Error("Invalid backup archive header");
  }
  let offset = MAGIC.length;
  const salt = raw.subarray(offset, offset + SALT_LEN);
  offset += SALT_LEN;
  const iv = raw.subarray(offset, offset + IV_LEN);
  offset += IV_LEN;
  const tag = raw.subarray(offset, offset + TAG_LEN);
  offset += TAG_LEN;
  const ciphertext = raw.subarray(offset);

  const key = deriveKey(passphrase, salt);
  const decipher = crypto.createDecipheriv("aes-256-gcm", key, iv);
  decipher.setAuthTag(tag);
  const plaintext = Buffer.concat([decipher.update(ciphertext), decipher.final()]);
  fs.writeFileSync(outPath, plaintext, { mode: 0o600 });
}

const [mode, inPath, outPath] = process.argv.slice(2);
const passphrase = (process.env.HERMES_BACKUP_KEY || "").trim();

if (!passphrase || passphrase.length < 16) {
  console.error("[fatal] HERMES_BACKUP_KEY env var must be set (>= 16 chars)");
  process.exit(1);
}
if (!inPath || !outPath || (mode !== "encrypt" && mode !== "decrypt")) {
  console.error("Usage: node crypto_aes_gcm.mjs <encrypt|decrypt> <inPath> <outPath>");
  process.exit(1);
}

try {
  if (mode === "encrypt") {
    encryptFile(inPath, outPath, passphrase);
  } else {
    decryptFile(inPath, outPath, passphrase);
  }
} catch (err) {
  console.error(`[fatal] ${mode} failed: ${err.message}`);
  process.exit(1);
}
