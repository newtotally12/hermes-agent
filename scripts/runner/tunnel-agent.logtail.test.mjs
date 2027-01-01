import assert from "node:assert/strict";
import test from "node:test";
import { redactGatewayLogTail } from "./tunnel-agent.mjs";

test("log tail keeps storage failures and redacts secrets", () => {
  const tail = redactGatewayLogTail([
    "INFO chat text should not appear",
    "WARNING gateway.session_local_recovery: Local session local-abc receipt refused: storage_unavailable",
    "ERROR authorization: Bearer super-secret-token",
    "database is locked",
  ].join("\n"));
  assert.equal(tail.length, 3);
  assert.match(tail[0], /storage_unavailable/);
  assert.doesNotMatch(tail.join("\n"), /super-secret-token/);
  assert.doesNotMatch(tail.join("\n"), /chat text/);
});
