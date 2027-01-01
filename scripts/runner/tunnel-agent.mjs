/**
 * Runner-side outbound WSS tunnel agent.
 * Connects outbound to the Gateway's /_tunnel endpoint and proxies HTTP + streaming + WebSockets
 * transparently to the local Hermes Webapp listener (default http://127.0.0.1:9120).
 */

import http from "node:http";
import crypto from "node:crypto";
import { execFile } from "node:child_process";
import { WebSocket } from "ws";

const WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

const LOG_KEEP = /storage_unavailable|receipt refused|database is locked|unable to open|WARNING|ERROR|error/i;
const SECRETISH = /(token|secret|password|api[_-]?key|authorization|bearer)\s*[:=]\s*\S+/gi;

export function redactGatewayLogTail(text, limit = 40) {
  const lines = [];
  for (const raw of String(text || "").split(/\r?\n/)) {
    if (!LOG_KEEP.test(raw)) continue;
    const line = raw
      .replace(/\bBearer\s+\S+/gi, "Bearer ***")
      .replace(SECRETISH, "$1=***")
      .slice(0, 300);
    lines.push(line);
  }
  return lines.slice(-limit);
}
const HOP_BY_HOP_WS = new Set([
  "connection",
  "upgrade",
  "host",
  "sec-websocket-key",
  "sec-websocket-version",
  "sec-websocket-extensions",
  "sec-websocket-protocol",
  "sec-websocket-accept",
]);

const FRAME = Object.freeze({
  CTRL_STATUS: 0x01,
  CTRL_PING: 0x02,
  CTRL_PONG: 0x03,
  CTRL_SHUTDOWN: 0x04,

  HTTP_REQ_OPEN: 0x10,
  HTTP_REQ_DATA: 0x11,
  HTTP_REQ_END: 0x12,
  HTTP_RES_HEAD: 0x13,
  HTTP_RES_DATA: 0x14,
  HTTP_RES_END: 0x15,
  HTTP_ABORT: 0x16,

  WS_OPEN: 0x20,
  WS_OPEN_OK: 0x21,
  WS_OPEN_ERR: 0x22,
  WS_FRAME: 0x23,
  WS_CLOSE: 0x24,
});

const FLAG_BINARY = 0x01;
const HEADER_BYTES = 6;

function encodeFrame(type, streamId, payload = null, flags = 0) {
  let body;
  if (payload === null || payload === undefined) {
    body = Buffer.alloc(0);
  } else if (Buffer.isBuffer(payload)) {
    body = payload;
  } else if (payload instanceof Uint8Array) {
    body = Buffer.from(payload.buffer, payload.byteOffset, payload.byteLength);
  } else if (typeof payload === "string") {
    body = Buffer.from(payload, "utf8");
  } else {
    body = Buffer.from(JSON.stringify(payload), "utf8");
  }
  const out = Buffer.allocUnsafe(HEADER_BYTES + body.length);
  out[0] = type;
  out.writeUInt32BE(streamId >>> 0, 1);
  out[5] = flags & 0xff;
  if (body.length > 0) body.copy(out, HEADER_BYTES);
  return out;
}

function decodeFrame(buf) {
  const b = Buffer.isBuffer(buf) ? buf : Buffer.from(buf);
  if (b.length < HEADER_BYTES) throw new Error("Malformed frame");
  return {
    type: b[0],
    streamId: b.readUInt32BE(1),
    flags: b[5],
    payload: b.subarray(HEADER_BYTES),
  };
}

function signTunnelAuth(secret, ts, nonce, runId) {
  return crypto
    .createHmac("sha256", secret)
    .update(`${ts}:${nonce}:${runId}`)
    .digest("hex");
}

function pairsToHeaderObj(pairs) {
  const out = {};
  for (const [k, v] of pairs || []) {
    const lower = String(k).toLowerCase();
    if (lower in out) {
      if (Array.isArray(out[lower])) out[lower].push(v);
      else out[lower] = [out[lower], v];
    } else {
      out[lower] = v;
    }
  }
  return out;
}

function rawHeadersToPairs(rawHeaders) {
  const pairs = [];
  for (let i = 0; i < rawHeaders.length; i += 2) {
    pairs.push([rawHeaders[i], rawHeaders[i + 1]]);
  }
  return pairs;
}

/**
 * Open the local Hermes WebSocket without requiring a selected subprotocol.
 *
 * `ws` aborts the handshake when the client offered protocols and the server
 * selects none ("Server sent no subprotocol"). Hermes does that when the ticket
 * is in the query string even if the client also offered `hermes-gateway-v1`.
 * Offer the protocols, accept either a selected protocol or none, and expose
 * the selection on `socket.protocol` (empty string when Hermes selected none).
 */
export function openUpstreamWebSocket(targetUrl, protocols, options = {}) {
  const offered = Array.isArray(protocols) ? protocols.filter(Boolean) : [];
  const socket = new WebSocket(null, [], { autoPong: true });
  socket._isServer = false;
  socket._readyState = WebSocket.CONNECTING;

  const url = new URL(targetUrl);
  const key = crypto.randomBytes(16).toString("base64");
  const headers = {};
  for (const [name, value] of Object.entries(options.headers || {})) {
    if (!HOP_BY_HOP_WS.has(String(name).toLowerCase())) headers[name] = value;
  }
  headers.Host = `${url.hostname}:${url.port || (url.protocol === "wss:" ? 443 : 80)}`;
  headers.Upgrade = "websocket";
  headers.Connection = "Upgrade";
  headers["Sec-WebSocket-Key"] = key;
  headers["Sec-WebSocket-Version"] = "13";
  if (offered.length > 0) {
    headers["Sec-WebSocket-Protocol"] = offered.join(", ");
  }

  const req = http.request({
    host: url.hostname,
    port: url.port || 80,
    path: `${url.pathname}${url.search}`,
    headers,
  });
  socket._req = req;

  const fail = (err) => {
    if (socket.readyState === WebSocket.CONNECTING) {
      socket._readyState = WebSocket.CLOSED;
    }
    socket.emit("error", err);
  };

  req.on("upgrade", (res, netSocket, head) => {
    const digest = crypto.createHash("sha1").update(key + WS_GUID).digest("base64");
    if (res.headers["sec-websocket-accept"] !== digest) {
      netSocket.destroy();
      fail(new Error("Invalid Sec-WebSocket-Accept header"));
      return;
    }
    const selected = String(res.headers["sec-websocket-protocol"] || "");
    if (selected && offered.length > 0 && !offered.includes(selected)) {
      netSocket.destroy();
      fail(new Error("Server sent an invalid subprotocol"));
      return;
    }
    socket._protocol = selected;
    socket.setSocket(netSocket, head, {
      maxPayload: options.maxPayload,
      allowSynchronousEvents: true,
    });
  });

  req.on("response", (res) => {
    socket.emit("unexpected-response", req, res);
  });
  req.on("error", fail);
  req.end();

  const originalClose = socket.close.bind(socket);
  socket.close = (code, reason) => {
    if (socket.readyState === WebSocket.CONNECTING) {
      try {
        req.destroy();
      } catch {}
      socket._readyState = WebSocket.CLOSED;
      socket.emit("close", 1006, Buffer.alloc(0));
      return;
    }
    originalClose(code, reason);
  };

  return socket;
}

function sanitizeWsCloseCode(code) {
  if (typeof code !== "number" || !Number.isInteger(code)) return 1000;
  if (code === 1000 || (code >= 1001 && code <= 1014 && code !== 1004 && code !== 1005 && code !== 1006)) {
    return code;
  }
  if (code >= 3000 && code <= 4999) return code;
  return 1000;
}

export function createTunnelAgent(config = {}) {
  const {
    gatewayUrl,
    sharedSecret,
    runId = process.env.GITHUB_RUN_ID || `local-${process.pid}`,
    hermesHost = "127.0.0.1",
    hermesPort = 9120,
    healthPath = "/api/status",
    healthPollMs = 2000,
    idleTimeoutMs = 30 * 60_000,
    maxRuntimeMs = 330 * 60_000,
    onShutdownRequested = null,
    logger = console,
  } = config;

  const tunnelUrl = gatewayUrl
    .replace(/^http:\/\//i, "ws://")
    .replace(/^https:\/\//i, "wss://")
    .replace(/\/+$/, "") + "/_tunnel";

  const httpAgent = new http.Agent({ keepAlive: true, maxSockets: 64 });
  const httpReqs = new Map();
  const wsUpstreams = new Map();

  let ws = null;
  let stopped = false;
  let hermesReady = false;
  let reconnectDelayMs = 1000;
  let reconnectTimer = null;
  let lastActivityAt = Date.now();
  const startedAt = Date.now();

  function touchActivity() {
    lastActivityAt = Date.now();
  }

  function send(buf) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    try {
      ws.send(buf, { binary: true });
      return true;
    } catch {
      return false;
    }
  }

  let hermesBusy = false;
  let busyConfirmed = false;
  let resumeAfterShutdown = false;
  let logTail = [];
  const cronDueSoonMs = 5 * 60_000;

  function refreshLogTail() {
    execFile("docker", ["logs", "--tail", "120", "hermes-live"], { timeout: 3000, maxBuffer: 256 * 1024 }, (err, stdout, stderr) => {
      if (err && !stdout && !stderr) return;
      const next = redactGatewayLogTail(`${stdout || ""}\n${stderr || ""}`);
      const changed = next.join("\n") !== logTail.join("\n");
      logTail = next;
      if (changed) sendStatus();
    });
  }

  function sendStatus(overrideState = null) {
    const activeStreams = httpReqs.size + wsUpstreams.size;
    const state =
      overrideState ||
      (hermesReady ? (activeStreams > 0 || hermesBusy ? "BUSY" : "READY") : "BOOTSTRAPPING");
    send(
      encodeFrame(FRAME.CTRL_STATUS, 0, {
        state,
        hermesReady,
        runId,
        activeStreams,
        busy: hermesBusy,
        busyConfirmed,
        resumeAfterShutdown,
        logTail,
      })
    );
  }

  function hermesAuthHeaders() {
    const headers = { Host: `127.0.0.1:${hermesPort}` };
    const token = (process.env.HERMES_DASHBOARD_SESSION_TOKEN || "").trim();
    if (token) headers["X-Hermes-Session-Token"] = token;
    return headers;
  }

  function hermesGetJson(path) {
    return new Promise((resolve) => {
      const req = http.request(
        {
          host: hermesHost,
          port: hermesPort,
          path,
          method: "GET",
          headers: hermesAuthHeaders(),
          timeout: 4000,
        },
        (res) => {
          const chunks = [];
          res.on("data", (chunk) => chunks.push(chunk));
          res.on("end", () => {
            if (res.statusCode < 200 || res.statusCode >= 300) {
              resolve(null);
              return;
            }
            try {
              resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));
            } catch {
              resolve(null);
            }
          });
        }
      );
      req.on("error", () => resolve(null));
      req.on("timeout", () => {
        req.destroy();
        resolve(null);
      });
      req.end();
    });
  }

  function parseTimeMs(value) {
    if (typeof value === "number" && Number.isFinite(value)) {
      return value < 1e12 ? value * 1000 : value;
    }
    if (typeof value === "string" && value.trim()) {
      const ms = Date.parse(value);
      return Number.isFinite(ms) ? ms : null;
    }
    return null;
  }

  /**
   * Work that must keep the runner alive after the phone disconnects.
   * Primary signal: authenticated GET /api/status `gateway_busy` / `active_agents`
   * (turns, managed workers, running cron, API runs, deferred workers, delegations).
   * Also: /api/sessions rows with turn_started_at, and /api/cron/jobs due within 5 minutes.
   * Unreadable signals fail safe as busy.
   */
  async function probeHermesWork() {
    const status = await hermesGetJson("/api/status");
    if (!status || (status.gateway_busy === undefined && status.active_agents === undefined)) {
      return { busy: true, confirmed: false, readable: false, reason: "status_unreadable" };
    }
    if (status.gateway_busy === true || Number(status.active_agents) > 0) {
      return { busy: true, confirmed: true, readable: true, reason: "gateway_busy" };
    }

    const sessionsBody = await hermesGetJson("/api/sessions?limit=50&order=recent");
    if (!sessionsBody || !Array.isArray(sessionsBody.sessions)) {
      return { busy: true, confirmed: false, readable: false, reason: "sessions_unreadable" };
    }
    if (sessionsBody.sessions.some((row) => row && row.turn_started_at)) {
      return { busy: true, confirmed: true, readable: true, reason: "session_turn" };
    }

    const cronBody = await hermesGetJson("/api/cron/jobs?profile=all");
    const jobs = Array.isArray(cronBody) ? cronBody : Array.isArray(cronBody?.jobs) ? cronBody.jobs : null;
    if (!jobs) {
      return { busy: true, confirmed: false, readable: false, reason: "cron_unreadable" };
    }
    const now = Date.now();
    const cronSoon = jobs.some((job) => {
      if (!job || job.enabled === false || job.state === "paused") return false;
      const next = parseTimeMs(job.next_run_at);
      return next !== null && next <= now + cronDueSoonMs;
    });
    if (cronSoon) return { busy: true, confirmed: true, readable: true, reason: "cron_due_soon" };
    return { busy: false, confirmed: false, readable: true, reason: "idle" };
  }

  function probeHermes() {
    return new Promise((resolve) => {
      const req = http.request(
        {
          host: hermesHost,
          port: hermesPort,
          path: healthPath,
          method: "GET",
          headers: { Host: `127.0.0.1:${hermesPort}` },
          timeout: 3000,
        },
        (res) => {
          res.resume();
          // 503 gateway_not_ready is returned while the Webapp is still booting.
          resolve(res.statusCode >= 200 && res.statusCode < 300);
        }
      );
      req.on("error", () => resolve(false));
      req.on("timeout", () => {
        req.destroy();
        resolve(false);
      });
      req.end();
    });
  }

  function cleanupStreams() {
    for (const [id, req] of httpReqs) {
      try {
        req.destroy();
      } catch {}
      httpReqs.delete(id);
    }
    for (const [id, uws] of wsUpstreams) {
      try {
        uws.close(1001, "tunnel_closed");
      } catch {}
      wsUpstreams.delete(id);
    }
  }

  function handleMessage(rawData) {
    let frame;
    try {
      frame = decodeFrame(rawData);
    } catch {
      return;
    }

    const { type, streamId, flags, payload } = frame;

    if (type === FRAME.CTRL_PING) {
      send(encodeFrame(FRAME.CTRL_PONG, 0));
      return;
    }
    if (type === FRAME.CTRL_PONG) {
      return;
    }
    if (type === FRAME.CTRL_SHUTDOWN) {
      logger.log("[agent] Shutdown requested by Gateway");
      triggerShutdown("gateway-shutdown");
      return;
    }

    // ---- HTTP Proxy ----
    if (type === FRAME.HTTP_REQ_OPEN) {
      touchActivity();
      let meta;
      try {
        meta = JSON.parse(payload.toString("utf8"));
      } catch {
        send(encodeFrame(FRAME.HTTP_ABORT, streamId));
        return;
      }

      const headers = pairsToHeaderObj(meta.headers);
      const req = http.request(
        {
          host: hermesHost,
          port: hermesPort,
          method: meta.method || "GET",
          path: meta.url || "/",
          headers,
          agent: httpAgent,
        },
        (res) => {
          touchActivity();
          send(
            encodeFrame(FRAME.HTTP_RES_HEAD, streamId, {
              statusCode: res.statusCode,
              statusMessage: res.statusMessage || "",
              headers: rawHeadersToPairs(res.rawHeaders),
            })
          );
          res.on("data", (chunk) => {
            touchActivity();
            send(encodeFrame(FRAME.HTTP_RES_DATA, streamId, chunk));
          });
          res.on("end", () => {
            touchActivity();
            send(encodeFrame(FRAME.HTTP_RES_END, streamId));
            httpReqs.delete(streamId);
          });
          res.on("error", () => {
            send(encodeFrame(FRAME.HTTP_ABORT, streamId));
            httpReqs.delete(streamId);
          });
        }
      );

      req.on("error", () => {
        send(encodeFrame(FRAME.HTTP_ABORT, streamId));
        httpReqs.delete(streamId);
      });

      httpReqs.set(streamId, req);
      return;
    }

    if (type === FRAME.HTTP_REQ_DATA) {
      touchActivity();
      const req = httpReqs.get(streamId);
      if (req && !req.destroyed) req.write(payload);
      return;
    }

    if (type === FRAME.HTTP_REQ_END) {
      touchActivity();
      const req = httpReqs.get(streamId);
      if (req && !req.destroyed) req.end();
      return;
    }

    if (type === FRAME.HTTP_ABORT) {
      const req = httpReqs.get(streamId);
      if (req) {
        try {
          req.destroy();
        } catch {}
        httpReqs.delete(streamId);
      }
      return;
    }

    // ---- WebSocket Proxy ----
    if (type === FRAME.WS_OPEN) {
      touchActivity();
      let meta;
      try {
        meta = JSON.parse(payload.toString("utf8"));
      } catch {
        send(encodeFrame(FRAME.WS_OPEN_ERR, streamId, { statusCode: 400, message: "bad_open" }));
        return;
      }

      const headers = pairsToHeaderObj(meta.headers);
      const protocols = Array.isArray(meta.protocols) && meta.protocols.length > 0 ? meta.protocols : undefined;
      const targetUrl = `ws://${hermesHost}:${hermesPort}${meta.url || "/api/ws"}`;

      const uws = openUpstreamWebSocket(targetUrl, protocols, {
        headers,
        maxPayload: 32 * 1024 * 1024,
      });

      let opened = false;
      wsUpstreams.set(streamId, uws);

      uws.on("open", () => {
        opened = true;
        touchActivity();
        send(encodeFrame(FRAME.WS_OPEN_OK, streamId, { protocol: uws.protocol || "" }));
      });

      uws.on("unexpected-response", (_req, res) => {
        res.resume();
        if (!opened) {
          send(
            encodeFrame(FRAME.WS_OPEN_ERR, streamId, {
              statusCode: res.statusCode || 502,
              message: res.statusMessage || "upstream_rejected",
            })
          );
          wsUpstreams.delete(streamId);
        }
      });

      uws.on("message", (data, isBinary) => {
        touchActivity();
        const buf = Buffer.isBuffer(data) ? data : Buffer.from(data);
        send(encodeFrame(FRAME.WS_FRAME, streamId, buf, isBinary ? FLAG_BINARY : 0));
      });

      uws.on("close", (code, reasonBuf) => {
        touchActivity();
        const reason = reasonBuf ? reasonBuf.toString("utf8") : "";
        if (!opened) {
          send(encodeFrame(FRAME.WS_OPEN_ERR, streamId, { statusCode: 502, message: reason || "closed" }));
        } else {
          send(encodeFrame(FRAME.WS_CLOSE, streamId, { code, reason }));
        }
        wsUpstreams.delete(streamId);
      });

      uws.on("error", (err) => {
        if (!opened) {
          send(
            encodeFrame(FRAME.WS_OPEN_ERR, streamId, {
              statusCode: 502,
              message: err?.message || "upstream_error",
            })
          );
          wsUpstreams.delete(streamId);
        }
      });
      return;
    }

    if (type === FRAME.WS_FRAME) {
      touchActivity();
      const uws = wsUpstreams.get(streamId);
      if (uws && uws.readyState === WebSocket.OPEN) {
        const isBinary = (flags & FLAG_BINARY) !== 0;
        try {
          uws.send(isBinary ? payload : payload.toString("utf8"), { binary: isBinary });
        } catch {}
      }
      return;
    }

    if (type === FRAME.WS_CLOSE) {
      const uws = wsUpstreams.get(streamId);
      if (uws) {
        let code = 1000;
        let reason = "";
        try {
          const meta = JSON.parse(payload.toString("utf8"));
          code = sanitizeWsCloseCode(meta.code);
          reason = String(meta.reason || "").slice(0, 120);
        } catch {}
        try {
          uws.close(code, reason);
        } catch {}
        wsUpstreams.delete(streamId);
      }
    }
  }

  function connect() {
    if (stopped) return;
    const ts = String(Date.now());
    const nonce = crypto.randomBytes(16).toString("hex");
    const sig = signTunnelAuth(sharedSecret, ts, nonce, runId);

    logger.log(`[agent] Connecting outbound tunnel to ${tunnelUrl} (runId=${runId})`);
    const socket = new WebSocket(tunnelUrl, {
      headers: {
        "x-runner-ts": ts,
        "x-runner-nonce": nonce,
        "x-runner-id": runId,
        "x-runner-sig": sig,
      },
      maxPayload: 32 * 1024 * 1024,
      handshakeTimeout: 15_000,
    });

    ws = socket;

    socket.on("open", () => {
      reconnectDelayMs = 1000;
      logger.log(`[agent] Tunnel connected (hermesReady=${hermesReady})`);
      sendStatus();
    });

    socket.on("message", (data) => handleMessage(data));

    socket.on("close", (code) => {
      if (ws === socket) ws = null;
      cleanupStreams();
      if (stopped) return;
      logger.warn(`[agent] Tunnel closed (code=${code}); reconnecting in ${reconnectDelayMs}ms...`);
      reconnectTimer = setTimeout(() => connect(), reconnectDelayMs);
      reconnectTimer.unref?.();
      reconnectDelayMs = Math.min(reconnectDelayMs * 2, 15_000);
    });

    socket.on("error", (err) => {
      logger.warn(`[agent] Tunnel error: ${err?.message || err}`);
    });
  }

  const healthTimer = setInterval(async () => {
    if (stopped) return;
    refreshLogTail();
    const ready = await probeHermes();
    if (ready !== hermesReady) {
      hermesReady = ready;
      logger.log(`[agent] Local Hermes readiness changed -> ${hermesReady}`);
      sendStatus();
    }

    const work = hermesReady
      ? await probeHermesWork()
      : { busy: false, confirmed: false, readable: true, reason: "not_ready" };
    if (!work.readable) {
      logger.warn(`[agent] Hermes work signal unreadable (${work.reason}); treating as busy without confirming resume`);
    }
    busyConfirmed = Boolean(work.confirmed);
    if (work.busy !== hermesBusy) {
      hermesBusy = work.busy;
      logger.log(`[agent] Hermes work state -> ${hermesBusy ? "busy" : "idle"} (${work.reason})`);
      sendStatus();
    } else {
      hermesBusy = work.busy;
    }

    const now = Date.now();
    const active = httpReqs.size + wsUpstreams.size;
    if (active > 0 || hermesBusy) {
      touchActivity();
    } else if (hermesReady && idleTimeoutMs > 0 && now - lastActivityAt >= idleTimeoutMs) {
      logger.log(`[agent] Idle timeout (${Math.round(idleTimeoutMs / 60_000)}m) reached; shutting down cleanly`);
      triggerShutdown("idle-timeout");
      return;
    }

    if (maxRuntimeMs > 0 && now - startedAt >= maxRuntimeMs) {
      if (busyConfirmed) {
        resumeAfterShutdown = true;
        logger.log(
          `[agent] Max runtime (${Math.round(maxRuntimeMs / 60_000)}m) reached while Hermes confirmed busy (${work.reason}); shutting down for backup`
        );
      } else if (hermesBusy) {
        resumeAfterShutdown = false;
        logger.log(
          `[agent] Max runtime (${Math.round(maxRuntimeMs / 60_000)}m) reached while Hermes work was unconfirmed (${work.reason}); shutting down for backup without resume`
        );
      } else {
        logger.log(`[agent] Max runtime (${Math.round(maxRuntimeMs / 60_000)}m) reached; shutting down cleanly for backup`);
      }
      triggerShutdown("max-runtime");
    }
  }, healthPollMs);
  healthTimer.unref?.();

  function triggerShutdown(reason = "signal") {
    if (stopped) return;
    stopped = true;
    clearInterval(healthTimer);
    if (reconnectTimer) clearTimeout(reconnectTimer);
    sendStatus("STOPPING");
    cleanupStreams();
    if (ws && ws.readyState <= WebSocket.OPEN) {
      try {
        ws.close(1000, reason);
      } catch {}
    }
    httpAgent.destroy();
    if (typeof onShutdownRequested === "function") {
      onShutdownRequested(reason);
    }
  }

  connect();

  return {
    stop: triggerShutdown,
    isReady: () => hermesReady,
  };
}

// CLI entrypoint when executed directly
if (import.meta.url === `file://${process.argv[1]}`) {
  const gatewayUrl = (process.env.GATEWAY_URL || "").trim();
  const sharedSecret = (process.env.RUNNER_SHARED_SECRET || "").trim();
  if (!gatewayUrl || !sharedSecret) {
    console.error("[fatal] GATEWAY_URL and RUNNER_SHARED_SECRET are required");
    process.exit(1);
  }

  const agent = createTunnelAgent({
    gatewayUrl,
    sharedSecret,
    runId: process.env.GITHUB_RUN_ID || `runner-${process.pid}`,
    hermesHost: process.env.HERMES_LOCAL_HOST || "127.0.0.1",
    hermesPort: Number(process.env.HERMES_LOCAL_PORT || 9120),
    idleTimeoutMs: Number(process.env.IDLE_TIMEOUT_MINUTES || 30) * 60_000,
    maxRuntimeMs: Number(process.env.MAX_RUNTIME_MINUTES || 330) * 60_000,
    onShutdownRequested: (reason) => {
      console.log(`[agent] Exiting cleanly (reason=${reason})`);
      setTimeout(() => process.exit(0), 250);
    },
  });

  for (const sig of ["SIGINT", "SIGTERM"]) {
    process.once(sig, () => agent.stop(sig));
  }
}
