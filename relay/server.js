import { WebSocketServer } from "ws";
import http from "http";

const port = Number(process.env.PORT || 8080);
const server = http.createServer((req, res) => {
  res.writeHead(200, { "content-type": "text/plain; charset=utf-8" });
  res.end("Primus Presenter remote relay\n");
});

const wss = new WebSocketServer({ server, path: "/ws" });
/** @type {Map<string, { host: WebSocket|null, clients: Set<WebSocket> }>} */
const rooms = new Map();

function getRoom(session) {
  let room = rooms.get(session);
  if (!room) { room = { host: null, clients: new Set() }; rooms.set(session, room); }
  return room;
}
function cleanup(session) {
  const room = rooms.get(session);
  if (!room) return;
  if (!room.host && room.clients.size === 0) rooms.delete(session);
}
function send(ws, obj) {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj));
}

wss.on("connection", (ws, req) => {
  const url = new URL(req.url || "/", `http://${req.headers.host || "localhost"}`);
  const role = url.searchParams.get("role");
  const session = (url.searchParams.get("session") || "").trim();
  const token = (url.searchParams.get("token") || "").trim();
  if (!session || !token || (role !== "host" && role !== "client")) {
    ws.close(1008, "invalid params");
    return;
  }
  const room = getRoom(session);
  ws._pp = { role, session, token };

  if (role === "host") {
    if (room.host && room.host.readyState === 1) {
      try { room.host.close(1012, "replaced"); } catch {}
    }
    // If host token changed (rotated/stopped), drop existing clients so old links stop working.
    if (room.token && room.token !== token) {
      for (const c of room.clients) {
        try { c.close(1008, "session expired"); } catch {}
      }
      room.clients.clear();
    }
    room.token = token;
    room.host = ws;
    send(ws, { type: "relay-status", role: "host", clients: room.clients.size });
    for (const c of room.clients) send(c, { type: "relay-status", host: true });
  } else {
    if (room.host && room.host._pp?.token !== token) {
      ws.close(1008, "bad token");
      cleanup(session);
      return;
    }
    room.clients.add(ws);
    send(ws, { type: "relay-status", role: "client", host: Boolean(room.host && room.host.readyState === 1) });
    if (room.host) send(room.host, { type: "relay-status", role: "host", clients: room.clients.size });
  }

  ws.on("message", (data) => {
    let msg;
    try { msg = JSON.parse(data.toString()); } catch { return; }
    const room = getRoom(session);
    if (ws._pp.role === "client") {
      if (room.host && room.host.readyState === 1) send(room.host, msg);
    } else {
      for (const c of room.clients) send(c, msg);
    }
  });

  ws.on("close", (code) => {
    const room = getRoom(session);
    if (ws._pp.role === "host") {
      if (room.host === ws) {
        room.host = null;
        // Stop/app close: drop clients so old session cannot keep controlling/viewing.
        // On normal host replacement we keep clients (new host will take over).
        if (code !== 1012) {
          for (const c of room.clients) {
            try { c.close(1001, "host disconnected"); } catch {}
          }
          room.clients.clear();
        } else {
          for (const c of room.clients) send(c, { type: "relay-status", host: false });
        }
      }
    } else {
      room.clients.delete(ws);
      if (room.host) send(room.host, { type: "relay-status", role: "host", clients: room.clients.size });
    }
    cleanup(session);
  });
});

server.listen(port, () => console.log(`relay listening on :${port}`));
