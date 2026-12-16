// Bun WebSocket transport helper for gdictate's Anthropic STT client.
//
// Claude Code itself is a Bun-compiled binary that opens its dictation stream
// with `import WebSocket from "ws"`. Running the WebSocket upgrade through
// Bun's native `ws` module reproduces Claude Code's exact wire fingerprint:
//   - BoringSSL TLS ClientHello (cipher suite order, extensions, ALPN http/1.1)
//   - Exact HTTP/1.1 Upgrade header order & casing (including permessage-deflate)
//   - Exact initial + periodic KeepAlive, binary PCM framing, CloseStream
//
// Protocol over stdin/stdout (newline-delimited JSON; binary audio is base64):
//   stdin  -> {"op":"open","url":...,"headers":...,"timeoutMs":20000}
//          -> {"op":"audio","b64":...}
//          -> {"op":"close_stream"}
//          -> {"op":"close"}
//   stdout <- {"ev":"open","headers":{...}}
//          <- {"ev":"message","text":...}
//          <- {"ev":"upgrade_rejected","status":...,"headers":{...}}
//          <- {"ev":"error","message":...}
//          <- {"ev":"close","code":...,"reason":...}

import WebSocket from "ws";

const KEEPALIVE_FRAME = '{"type":"KeepAlive"}';
const CLOSE_FRAME = '{"type":"CloseStream"}';
const KEEPALIVE_INTERVAL_MS = 8000;

let ws = null;
let keepaliveTimer = null;
let closeStreamSent = false;
let upgradeRejected = false;

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

function clearKeepalive() {
  if (keepaliveTimer !== null) {
    clearInterval(keepaliveTimer);
    keepaliveTimer = null;
  }
}

function handleOpen(cmd) {
  const url = String(cmd.url || "");
  const headers = cmd.headers && typeof cmd.headers === "object" ? cmd.headers : {};
  const timeoutMs = Number(cmd.timeoutMs || 20000);

  closeStreamSent = false;
  upgradeRejected = false;

  ws = new WebSocket(url, {
    headers,
    handshakeTimeout: timeoutMs,
  });

  ws.on("open", () => {
    const respHeaders = {};
    // Mirror official client: send initial KeepAlive immediately, then every 8s.
    try {
      ws.send(KEEPALIVE_FRAME);
    } catch {}
    keepaliveTimer = setInterval(() => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        try {
          ws.send(KEEPALIVE_FRAME);
        } catch {}
      }
    }, KEEPALIVE_INTERVAL_MS);
    emit({ ev: "open", headers: respHeaders });
  });

  ws.on("upgrade", (res) => {
    if (res && res.headers) {
      emit({ ev: "upgrade_headers", headers: res.headers });
    }
  });

  ws.on("message", (data, isBinary) => {
    if (isBinary) return;
    emit({ ev: "message", text: data.toString("utf8") });
  });

  ws.on("unexpected-response", (req, res) => {
    const status = res?.statusCode ?? 0;
    if (status === 101) return;
    upgradeRejected = true;
    try {
      res?.resume?.();
      req?.destroy?.();
    } catch {}
    emit({
      ev: "upgrade_rejected",
      status,
      headers: res?.headers || {},
    });
  });

  ws.on("error", (err) => {
    if (upgradeRejected) return;
    emit({ ev: "error", message: err?.message || String(err) });
  });

  ws.on("close", (code, reasonBuf) => {
    clearKeepalive();
    const reason = reasonBuf ? reasonBuf.toString("utf8") : "";
    emit({ ev: "close", code: Number(code || 1005), reason });
    process.exit(0);
  });
}

let leftover = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  leftover += chunk;
  let nl;
  while ((nl = leftover.indexOf("\n")) !== -1) {
    const line = leftover.slice(0, nl).trim();
    leftover = leftover.slice(nl + 1);
    if (!line) continue;
    let cmd;
    try {
      cmd = JSON.parse(line);
    } catch {
      continue;
    }
    if (cmd.op === "open") {
      handleOpen(cmd);
    } else if (cmd.op === "audio") {
      if (ws && ws.readyState === WebSocket.OPEN && !closeStreamSent && cmd.b64) {
        ws.send(Buffer.from(cmd.b64, "base64"));
      }
    } else if (cmd.op === "close_stream") {
      if (!closeStreamSent) {
        closeStreamSent = true;
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(CLOSE_FRAME);
        }
      }
    } else if (cmd.op === "close") {
      closeStreamSent = true;
      clearKeepalive();
      if (ws && ws.readyState === WebSocket.OPEN) {
        try {
          ws.close();
        } catch {}
      }
      setTimeout(() => process.exit(0), 50);
    }
  }
});

process.stdin.on("end", () => {
  clearKeepalive();
  if (ws && ws.readyState === WebSocket.OPEN) {
    try {
      ws.close();
    } catch {}
  }
  process.exit(0);
});
