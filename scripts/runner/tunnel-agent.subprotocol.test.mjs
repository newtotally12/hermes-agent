/**
 * Upstream WS open must succeed when Hermes accepts the upgrade but selects no
 * subprotocol (query-string ticket + offered hermes-gateway-v1), and must still
 * report hermes-gateway-v1 when Hermes selects it (ticket-in-subprotocol).
 *
 * Run from a directory that has `ws` installed:
 *   node --test tunnel-agent.subprotocol.test.mjs
 */

import assert from "node:assert/strict";
import http from "node:http";
import test from "node:test";
import { WebSocketServer, WebSocket } from "ws";
import { createTunnelAgent, openUpstreamWebSocket } from "./tunnel-agent.mjs";

const FRAME = {
  WS_OPEN: 0x20,
  WS_OPEN_OK: 0x21,
  WS_OPEN_ERR: 0x22,
  WS_FRAME: 0x23,
};

function encodeFrame(type, streamId, payload) {
  const body = Buffer.from(JSON.stringify(payload), "utf8");
  const out = Buffer.allocUnsafe(6 + body.length);
  out[0] = type;
  out.writeUInt32BE(streamId >>> 0, 1);
  out[5] = 0;
  body.copy(out, 6);
  return out;
}

function decodeFrame(buf) {
  return {
    type: buf[0],
    streamId: buf.readUInt32BE(1),
    payload: buf.subarray(6),
  };
}

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve(server.address().port));
  });
}

async function withHermes(handler) {
  const server = http.createServer();
  // Match Hermes: a query-string ticket accepts with no selected protocol;
  // a ticket offered as a subprotocol selects the public hermes-gateway-v1.
  const selecting = new WebSocketServer({
    noServer: true,
    handleProtocols: (protocols, req) => {
      const url = new URL(req.url, "http://127.0.0.1");
      const offered = [...protocols];
      if (offered.some((p) => p.startsWith("hermes-gateway-ticket."))) return "hermes-gateway-v1";
      if (url.searchParams.has("ticket")) return false;
      return offered.includes("hermes-gateway-v1") ? "hermes-gateway-v1" : false;
    },
  });
  server.on("upgrade", (req, socket, head) => {
    selecting.handleUpgrade(req, socket, head, (ws) => handler(ws));
  });
  const port = await listen(server);
  return {
    port,
    close: () =>
      new Promise((resolve) => {
        selecting.close();
        server.close(() => resolve());
      }),
  };
}

test("openUpstreamWebSocket accepts query ticket when Hermes selects no subprotocol", async () => {
  const hermes = await withHermes((ws) => {
    ws.on("message", (data) => ws.send(data));
  });
  try {
    const socket = openUpstreamWebSocket(
      `ws://127.0.0.1:${hermes.port}/api/ws?ticket=query-ticket`,
      ["hermes-gateway-v1"],
      { headers: { Origin: "https://example.test" } }
    );
    const opened = await new Promise((resolve, reject) => {
      socket.on("open", () => resolve(socket.protocol || ""));
      socket.on("error", reject);
    });
    assert.equal(opened, "");
    const echoed = await new Promise((resolve, reject) => {
      socket.on("message", (data) => resolve(data.toString()));
      socket.on("error", reject);
      socket.send("ping");
    });
    assert.equal(echoed, "ping");
    socket.close();
  } finally {
    await hermes.close();
  }
});

test("openUpstreamWebSocket reports hermes-gateway-v1 when Hermes selects it", async () => {
  const hermes = await withHermes(() => {});
  try {
    const socket = openUpstreamWebSocket(
      `ws://127.0.0.1:${hermes.port}/api/ws`,
      ["hermes-gateway-v1", "hermes-gateway-ticket.abc"],
      {}
    );
    const opened = await new Promise((resolve, reject) => {
      socket.on("open", () => resolve(socket.protocol || ""));
      socket.on("error", reject);
    });
    assert.equal(opened, "hermes-gateway-v1");
    socket.close();
  } finally {
    await hermes.close();
  }
});

test("tunnel WS_OPEN_OK reports the protocol Hermes actually selected", async () => {
  const hermes = await withHermes((ws) => {
    ws.on("message", (data) => ws.send(data));
  });

  const secret = "runner-shared-secret";
  const gateway = http.createServer();
  const tunnelWss = new WebSocketServer({ noServer: true });
  let tunnelSocket = null;
  gateway.on("upgrade", (req, socket, head) => {
    tunnelWss.handleUpgrade(req, socket, head, (ws) => {
      tunnelSocket = ws;
    });
  });
  const gatewayPort = await listen(gateway);

  const agent = createTunnelAgent({
    gatewayUrl: `http://127.0.0.1:${gatewayPort}`,
    sharedSecret: secret,
    runId: "test-run",
    hermesHost: "127.0.0.1",
    hermesPort: hermes.port,
    idleTimeoutMs: 0,
    maxRuntimeMs: 0,
    logger: { log() {}, warn() {} },
  });

  try {
    await new Promise((resolve, reject) => {
      const started = Date.now();
      const timer = setInterval(() => {
        if (tunnelSocket && tunnelSocket.readyState === WebSocket.OPEN) {
          clearInterval(timer);
          resolve();
        } else if (Date.now() - started > 3000) {
          clearInterval(timer);
          reject(new Error("tunnel did not connect"));
        }
      }, 20);
    });

    const openOk = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("no WS_OPEN_OK")), 3000);
      tunnelSocket.on("message", (data) => {
        const frame = decodeFrame(Buffer.from(data));
        if (frame.type === FRAME.WS_OPEN_OK || frame.type === FRAME.WS_OPEN_ERR) {
          clearTimeout(timer);
          resolve(frame);
        }
      });
      tunnelSocket.send(
        encodeFrame(FRAME.WS_OPEN, 7, {
          url: "/api/ws?ticket=query-ticket",
          headers: [["Origin", "https://example.test"]],
          protocols: ["hermes-gateway-v1"],
        }),
        { binary: true }
      );
    });

    assert.equal(openOk.type, FRAME.WS_OPEN_OK);
    assert.equal(JSON.parse(openOk.payload.toString("utf8")).protocol, "");
  } finally {
    agent.stop();
    tunnelWss.close();
    gateway.close();
    await hermes.close();
  }
});
