/**
 * Idle shutdown must wait while Hermes reports in-progress work, and a max-runtime
 * stop while busy must set resumeAfterShutdown on the STOPPING status frame.
 *
 * Run from a directory that has `ws` installed:
 *   node --test tunnel-agent.idle.test.mjs
 */

import assert from "node:assert/strict";
import http from "node:http";
import test from "node:test";
import { WebSocketServer } from "ws";
import { createTunnelAgent } from "./tunnel-agent.mjs";

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve(server.address().port));
  });
}

function decodeFrame(buf) {
  return {
    type: buf[0],
    payload: buf.subarray(6),
  };
}

async function startHermes(state) {
  const server = http.createServer((req, res) => {
    const token = req.headers["x-hermes-session-token"];
    if (req.url === "/api/status" && token !== "session-token") {
      // Signed-out /api/status stays public for the readiness probe, but omits busy fields.
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ gateway_running: true, gateway_state: "running" }));
      return;
    }
    if (token !== "session-token") {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "unauthorized" }));
      return;
    }
    if (req.url === "/api/status") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(state.status));
      return;
    }
    if (req.url.startsWith("/api/sessions")) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ sessions: state.sessions }));
      return;
    }
    if (req.url.startsWith("/api/cron/jobs")) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(state.jobs));
      return;
    }
    res.writeHead(404);
    res.end();
  });
  const port = await listen(server);
  return {
    port,
    close: () => new Promise((resolve) => server.close(() => resolve())),
  };
}

async function startGateway() {
  const frames = [];
  const server = http.createServer();
  const wss = new WebSocketServer({ noServer: true });
  let socket = null;
  server.on("upgrade", (req, sock, head) => {
    wss.handleUpgrade(req, sock, head, (ws) => {
      socket = ws;
      ws.on("message", (data) => frames.push(decodeFrame(Buffer.from(data))));
    });
  });
  const port = await listen(server);
  return {
    port,
    frames,
    get socket() {
      return socket;
    },
    close: () =>
      new Promise((resolve) => {
        wss.close();
        server.close(() => resolve());
      }),
  };
}

async function waitFor(predicate, timeoutMs = 3000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  throw new Error("timeout");
}

test("idle timeout does not fire while /api/status reports gateway_busy", async () => {
  process.env.HERMES_DASHBOARD_SESSION_TOKEN = "session-token";
  const hermes = await startHermes({
    status: { gateway_running: true, gateway_state: "running", gateway_busy: true, active_agents: 1 },
    sessions: [],
    jobs: [],
  });
  const gateway = await startGateway();
  let shutdownReason = null;
  const agent = createTunnelAgent({
    gatewayUrl: `http://127.0.0.1:${gateway.port}`,
    sharedSecret: "secret",
    runId: "idle-busy",
    hermesPort: hermes.port,
    healthPollMs: 40,
    idleTimeoutMs: 120,
    maxRuntimeMs: 0,
    logger: { log() {}, warn() {} },
    onShutdownRequested: (reason) => {
      shutdownReason = reason;
    },
  });
  try {
    await waitFor(() => gateway.socket);
    await new Promise((resolve) => setTimeout(resolve, 350));
    assert.equal(shutdownReason, null);
    assert.equal(agent.isReady(), true);
  } finally {
    agent.stop();
    await gateway.close();
    await hermes.close();
  }
});

test("unreadable Hermes work signal fails safe and blocks idle shutdown", async () => {
  process.env.HERMES_DASHBOARD_SESSION_TOKEN = "session-token";
  const hermes = await startHermes({
    status: { gateway_running: true, gateway_state: "running" },
    sessions: [],
    jobs: [],
  });
  const gateway = await startGateway();
  let shutdownReason = null;
  const agent = createTunnelAgent({
    gatewayUrl: `http://127.0.0.1:${gateway.port}`,
    sharedSecret: "secret",
    runId: "idle-unreadable",
    hermesPort: hermes.port,
    healthPollMs: 40,
    idleTimeoutMs: 120,
    maxRuntimeMs: 0,
    logger: { log() {}, warn() {} },
    onShutdownRequested: (reason) => {
      shutdownReason = reason;
    },
  });
  try {
    await waitFor(() => gateway.socket);
    await new Promise((resolve) => setTimeout(resolve, 350));
    assert.equal(shutdownReason, null);
  } finally {
    agent.stop();
    await gateway.close();
    await hermes.close();
  }
});

test("idle shutdown proceeds when Hermes reports no work", async () => {
  process.env.HERMES_DASHBOARD_SESSION_TOKEN = "session-token";
  const hermes = await startHermes({
    status: { gateway_running: true, gateway_state: "running", gateway_busy: false, active_agents: 0 },
    sessions: [{ id: "s1", turn_started_at: null }],
    jobs: [],
  });
  const gateway = await startGateway();
  let shutdownReason = null;
  const agent = createTunnelAgent({
    gatewayUrl: `http://127.0.0.1:${gateway.port}`,
    sharedSecret: "secret",
    runId: "idle-free",
    hermesPort: hermes.port,
    healthPollMs: 40,
    idleTimeoutMs: 150,
    maxRuntimeMs: 0,
    logger: { log() {}, warn() {} },
    onShutdownRequested: (reason) => {
      shutdownReason = reason;
    },
  });
  try {
    await waitFor(() => shutdownReason === "idle-timeout", 2000);
    assert.equal(shutdownReason, "idle-timeout");
  } finally {
    agent.stop();
    await gateway.close();
    await hermes.close();
  }
});

test("max runtime while busy sets resumeAfterShutdown on STOPPING status", async () => {
  process.env.HERMES_DASHBOARD_SESSION_TOKEN = "session-token";
  const hermes = await startHermes({
    status: { gateway_running: true, gateway_state: "running", gateway_busy: true, active_agents: 2 },
    sessions: [],
    jobs: [],
  });
  const gateway = await startGateway();
  let shutdownReason = null;
  const agent = createTunnelAgent({
    gatewayUrl: `http://127.0.0.1:${gateway.port}`,
    sharedSecret: "secret",
    runId: "max-busy",
    hermesPort: hermes.port,
    healthPollMs: 40,
    idleTimeoutMs: 0,
    maxRuntimeMs: 180,
    logger: { log() {}, warn() {} },
    onShutdownRequested: (reason) => {
      shutdownReason = reason;
    },
  });
  try {
    await waitFor(() => shutdownReason === "max-runtime", 2000);
    const stopping = gateway.frames
      .filter((frame) => frame.type === 0x01)
      .map((frame) => JSON.parse(frame.payload.toString("utf8")))
      .find((info) => info.state === "STOPPING");
    assert.ok(stopping);
    assert.equal(stopping.busy, true);
    assert.equal(stopping.busyConfirmed, true);
    assert.equal(stopping.resumeAfterShutdown, true);
  } finally {
    agent.stop();
    await gateway.close();
    await hermes.close();
  }
});

test("max runtime with unreadable status does not set resumeAfterShutdown", async () => {
  process.env.HERMES_DASHBOARD_SESSION_TOKEN = "session-token";
  const hermes = await startHermes({
    status: { gateway_running: true, gateway_state: "running" },
    sessions: [],
    jobs: [],
  });
  const gateway = await startGateway();
  let shutdownReason = null;
  const warnings = [];
  const agent = createTunnelAgent({
    gatewayUrl: `http://127.0.0.1:${gateway.port}`,
    sharedSecret: "secret",
    runId: "max-unreadable",
    hermesPort: hermes.port,
    healthPollMs: 40,
    idleTimeoutMs: 0,
    maxRuntimeMs: 180,
    logger: { log() {}, warn(msg) { warnings.push(String(msg)); } },
    onShutdownRequested: (reason) => {
      shutdownReason = reason;
    },
  });
  try {
    await waitFor(() => shutdownReason === "max-runtime", 2000);
    const stopping = gateway.frames
      .filter((frame) => frame.type === 0x01)
      .map((frame) => JSON.parse(frame.payload.toString("utf8")))
      .find((info) => info.state === "STOPPING");
    assert.ok(stopping);
    assert.equal(stopping.busy, true);
    assert.equal(stopping.busyConfirmed, false);
    assert.equal(stopping.resumeAfterShutdown, false);
    assert.ok(warnings.some((msg) => msg.includes("unreadable")));
  } finally {
    agent.stop();
    await gateway.close();
    await hermes.close();
  }
});
