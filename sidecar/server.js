#!/usr/bin/env node
// DenuvoWatch Steam sidecar.
//
// Everything that has to talk to Steam lives here, because `steam-user`
// connects to the connection managers over WebSocket - which is what Steam
// still accepts. The Red cog calls this over localhost and keeps doing the
// Discord half in Python.
//
//   GET  /health                      is Steam connected?
//   GET  /appinfo?appids=730,570      raw PICS appinfo per app
//   GET  /changes                     app ids Steam reported as changed
//   GET  /keys?depots=731,732         key status per depot, with source labels
//   POST /keys                        save {depot_id, key} or {keys: {id: key}}
//                                     to depotkeys.local.json (batch is atomic);
//                                     optional source records where a key came from
//   DELETE /keys?depot_id=731         remove a locally saved depot key
//   POST /diff                        download manifests and diff them
//   POST /admin/restart               exit so the bot or service manager restarts us
//
// Bound to 127.0.0.1 by default: it has no authentication and is not meant to
// face the internet. A shared token can be required with SIDECAR_TOKEN.
import http from "node:http";
import path from "node:path";
import fs from "node:fs";

import { PicsClient } from "./src/steam/pics.js";
import {
  loadDepotKeys,
  normalizeDepotKey,
  readKeyOrigins,
  readLocalKeysFile,
  removeKeyOrigin,
  removeLocalDepotKey,
  sanitizeKeyOrigin,
  setLocalDepotKey,
  setLocalDepotKeys,
  updateKeyOrigins,
  DEFAULT_DEPOT_KEYS_URL,
} from "./src/steam/depotkeys.js";
import { ManifestProvider } from "./src/steam/provider.js";
import { fetchDepotManifest } from "./src/steam/depot.js";
import { rawAppInfo } from "./src/rawappinfo.js";
import { diffDepots } from "./src/diffdepots.js";

const HOST = process.env.SIDECAR_HOST ?? "127.0.0.1";
const PORT = Number(process.env.SIDECAR_PORT ?? 8731);
const TOKEN = process.env.SIDECAR_TOKEN ?? "";
const DATA_DIR = process.env.SIDECAR_DATA ?? path.join(process.cwd(), "data");
const LOCAL_KEYS_FILE = path.join(DATA_DIR, "depotkeys.local.json");
const KEY_ORIGINS_FILE = path.join(DATA_DIR, "depotkeys.origins.json");
const PROVIDER_URL = process.env.MANIFEST_PROVIDER_URL ?? "https://gmrc.wudrm.com";
const KEYS_URL = process.env.STEAM_DEPOT_KEYS_URL ?? DEFAULT_DEPOT_KEYS_URL;
const MAX_BODY = 1_000_000;

const log = (msg) => console.log(`[${new Date().toISOString()}] ${msg}`);
const STARTED_AT = new Date().toISOString();

// ── state ──────────────────────────────────────────────────────────────────
const pics = new PicsClient({ log });
const provider = new ManifestProvider(PROVIDER_URL);
let depotKeys = {};
let keyLayerOf = () => null;
let preloadDepotKeys = () => {};
let remoteKeySource = null;
let keyOrigins = {};
let keySources = [];
let lastChangeNumber = 0;

// Steam pushes changelists; collect the app ids until the cog asks for them.
const pendingChanges = new Set();
pics.onAppChange((appid) => pendingChanges.add(String(appid)));

// ── helpers ────────────────────────────────────────────────────────────────
function send(res, status, body) {
  const data = Buffer.from(JSON.stringify(body));
  res.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "content-length": data.length,
  });
  res.end(data);
}

function authorised(req) {
  if (!TOKEN) return true;
  return (req.headers["x-sidecar-token"] ?? "") === TOKEN;
}

function remoteKeyLabel() {
  if (remoteKeySource === "cache") return "public list (cached)";
  if (remoteKeySource === "remote") return "public list";
  if (remoteKeySource === "stale cache") return "public list (stale cache)";
  return "public list";
}

function describeDepotKey(depotId) {
  const id = String(depotId ?? "").trim();
  if (!depotKeys[id]) return { has_key: false, source: null };
  if (keyOrigins[id]) return { has_key: true, source: keyOrigins[id] };
  const layer = keyLayerOf(id);
  if (layer === "env") return { has_key: true, source: "env (STEAM_DEPOT_KEYS)" };
  if (layer === "file") return { has_key: true, source: "local file (origin unknown)" };
  return { has_key: true, source: remoteKeyLabel() };
}

function rememberOrigins(keys, origin) {
  const label = sanitizeKeyOrigin(origin, "local file");
  const entries = {};
  for (const [depotId, key] of Object.entries(keys ?? {})) {
    const normalized = normalizeDepotKey(depotId, key);
    entries[normalized.depotId] = label;
  }
  try {
    updateKeyOrigins(KEY_ORIGINS_FILE, entries, label);
  } catch (error) {
    log(`Could not save depot key origins: ${error.message}`);
  }
  for (const [depotId, savedLabel] of Object.entries(entries)) {
    keyOrigins[depotId] = savedLabel;
  }
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const parts = [];
    req.on("data", (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY) {
        reject(new Error("Request body too large"));
        req.destroy();
        return;
      }
      parts.push(chunk);
    });
    req.on("end", () => {
      if (parts.length === 0) return resolve({});
      try {
        resolve(JSON.parse(Buffer.concat(parts).toString("utf8")));
      } catch (error) {
        reject(new Error(`Invalid JSON body: ${error.message}`));
      }
    });
    req.on("error", reject);
  });
}

const idList = (value) =>
  String(value ?? "")
    .split(",")
    .map((s) => s.trim())
    .filter((s) => /^\d+$/.test(s));

// ── routes ─────────────────────────────────────────────────────────────────
async function handle(req, res, url) {
  if (url.pathname === "/health") {
    return send(res, 200, {
      ok: true,
      pid: process.pid,
      started_at: STARTED_AT,
      connected: pics.connected,
      pending_changes: pendingChanges.size,
      last_change_number: lastChangeNumber,
      provider: provider.enabled ? PROVIDER_URL : null,
      key_sources: keySources,
    });
  }

  const needsSteam = ["/appinfo", "/changes", "/diff"];
  if (needsSteam.includes(url.pathname) && !pics.connected) {
    return send(res, 503, { error: "Not connected to Steam" });
  }

  if (url.pathname === "/appinfo") {
    const appids = idList(url.searchParams.get("appids")).map(Number);
    if (appids.length === 0) return send(res, 400, { error: "No appids given" });
    if (appids.length > 200) return send(res, 400, { error: "Too many appids (max 200)" });
    const apps = await rawAppInfo(pics, appids);
    return send(res, 200, { apps });
  }

  if (url.pathname === "/changes") {
    // Drain what Steam has reported since the last call.
    const apps = [...pendingChanges];
    pendingChanges.clear();
    return send(res, 200, { apps, connected: pics.connected });
  }

  if (url.pathname === "/keys" && req.method === "GET") {
    const depots = idList(url.searchParams.get("depots"));
    // @DarKnight594: batch-load missing depots once so Claude's per-depot readFileSync doesn't 2GB OOM Node
    preloadDepotKeys(depots);
    const have = {};
    const details = {};
    for (const depot of depots) {
      details[depot] = describeDepotKey(depot);
      have[depot] = details[depot].has_key;
    }
    return send(res, 200, { keys: have, details, sources: keySources });
  }

  if (url.pathname === "/keys" && req.method === "POST") {
    const body = await readBody(req);
    const source = path.basename(LOCAL_KEYS_FILE);
    const origin = sanitizeKeyOrigin(body.source, "local file");
    if (body.keys && typeof body.keys === "object" && !Array.isArray(body.keys)) {
      try {
        const saved = setLocalDepotKeys(LOCAL_KEYS_FILE, body.keys);
        // Update the live lookup too, so the next diff decrypts without a restart.
        for (const [depotId, key] of Object.entries(body.keys)) {
          const normalized = normalizeDepotKey(depotId, key);
          depotKeys[normalized.depotId] = normalized.key;
        }
        rememberOrigins(body.keys, origin);
        if (!keySources.includes(source)) keySources.push(source);
        log(
          `Depot keys saved: ${saved.added} added, ${saved.replaced} replaced, ` +
            `${saved.unchanged} unchanged (${origin})`
        );
        return send(res, 200, {
          ok: true,
          ...saved,
          sources: keySources,
        });
      } catch (error) {
        return send(res, 400, { error: error.message });
      }
    }
    try {
      const saved = setLocalDepotKey(LOCAL_KEYS_FILE, body.depot_id, body.key);
      // Update the live lookup too, so the next diff decrypts without a restart.
      depotKeys[saved.depotId] = saved.key;
      rememberOrigins({ [saved.depotId]: saved.key }, origin);
      if (!keySources.includes(source)) keySources.push(source);
      log(
        `Depot key saved for ${saved.depotId} (${saved.replaced ? "replaced" : "new"}, ${origin})`
      );
      return send(res, 200, {
        ok: true,
        depot_id: saved.depotId,
        replaced: saved.replaced,
        sources: keySources,
      });
    } catch (error) {
      return send(res, 400, { error: error.message });
    }
  }

  if (url.pathname === "/keys" && req.method === "DELETE") {
    const depotId = url.searchParams.get("depot_id") ?? "";
    try {
      const removed = removeLocalDepotKey(LOCAL_KEYS_FILE, depotId);
      // Drop the in-memory override; a remote/cache key (if any) takes over again.
      delete depotKeys[removed.depotId];
      delete keyOrigins[removed.depotId];
      try {
        removeKeyOrigin(KEY_ORIGINS_FILE, removed.depotId);
      } catch (error) {
        log(`Could not remove depot key origin: ${error.message}`);
      }
      if (removed.removed) log(`Local depot key removed for ${removed.depotId}`);
      return send(res, 200, {
        ok: true,
        depot_id: removed.depotId,
        removed: removed.removed,
        sources: keySources,
      });
    } catch (error) {
      return send(res, 400, { error: error.message });
    }
  }

  if (url.pathname === "/diff" && req.method === "POST") {
    const body = await readBody(req);
    const appid = Number(body.appid);
    if (!Number.isFinite(appid) || appid <= 0) {
      return send(res, 400, { error: "appid is required" });
    }
    if (!Array.isArray(body.depots) || body.depots.length === 0) {
      return send(res, 400, { error: "depots must be a non-empty array" });
    }
    const diffs = await diffDepots({
      appid,
      depots: body.depots,
      keys: depotKeys,
      provider,
      limit: Number(body.limit ?? 6),
      log,
    });
    return send(res, 200, { diffs });
  }

  if (url.pathname === "/filecounts" && req.method === "POST") {
    const body = await readBody(req);
    const depots = Array.isArray(body.depots) ? body.depots : [];
    const counts = {};
    await Promise.all(
      depots.slice(0, 20).map(async (entry) => {
        const depotId = String(entry?.depot_id ?? "").trim();
        const manifestId = String(entry?.manifest_id ?? "").trim();
        if (!/^\d+$/.test(depotId) || !/^\d+$/.test(manifestId)) return;
        try {
          const manifest = await fetchDepotManifest({ depotId, manifestId, keys: depotKeys, provider });
          counts[depotId] = manifest.files.filter((f) => !f.isDirectory).length;
        } catch (error) {
          log(`filecounts depot ${depotId} failed: ${error.message}`);
        }
      })
    );
    return send(res, 200, { counts });
  }

  if (url.pathname === "/admin/restart" && req.method === "POST") {
    // Let the bot (or systemd Restart=always) bring the process back.
    log("Restart requested over HTTP — exiting so the supervisor restarts us");
    send(res, 202, { ok: true, restarting: true });
    setTimeout(() => shutdown(), 100);
    return;
  }

  return send(res, 404, { error: "Unknown endpoint" });
}

function shutdown(code = 0) {
  try {
    pics.disconnect();
  } catch {
    // already gone
  }
  server.close(() => process.exit(code));
  server.closeIdleConnections?.();
  setTimeout(() => process.exit(code), 3000).unref();
}

// ── server ─────────────────────────────────────────────────────────────────
const server = http.createServer((req, res) => {
  const url = new URL(req.url, `http://${req.headers.host ?? "localhost"}`);
  if (!authorised(req)) return send(res, 401, { error: "Bad or missing sidecar token" });
  handle(req, res, url).catch((error) => {
    log(`${url.pathname} failed: ${error.message}`);
    if (!res.headersSent) send(res, 500, { error: String(error.message ?? error) });
  });
});

async function main() {
  fs.mkdirSync(DATA_DIR, { recursive: true });

  log(`Depot keys: loading (${KEYS_URL || "remote list disabled"})`);
  try {
    const loaded = await loadDepotKeys({
      keysFile: LOCAL_KEYS_FILE,
      cacheFile: path.join(DATA_DIR, "depotkeys.json"),
      keysUrl: KEYS_URL,
      warn: log,
    });
    depotKeys = loaded.keys;
    keyLayerOf = loaded.layerOf || (() => null);
    preloadDepotKeys = loaded.preload || (() => {});
    remoteKeySource = loaded.remoteSource ?? null;
    keySources = loaded.sources;
    try {
      const localKeys = readLocalKeysFile(LOCAL_KEYS_FILE);
      const storedOrigins = readKeyOrigins(KEY_ORIGINS_FILE);
      keyOrigins = {};
      for (const depotId of Object.keys(localKeys)) {
        if (storedOrigins[depotId]) keyOrigins[depotId] = storedOrigins[depotId];
      }
    } catch (error) {
      keyOrigins = {};
      log(`Depot key origins unavailable: ${error.message}`);
    }
    log(`Depot keys ready: ${keySources.join(", ") || "none"}`);
  } catch (error) {
    log(`Depot keys unavailable: ${error.message}`);
  }

  // Listen first: the cog should get an honest "not connected yet" rather
  // than a refused connection while Steam is still being reached.
  server.listen(PORT, HOST, () => log(`Sidecar listening on http://${HOST}:${PORT}`));
  connectForever();
}

/** Keep trying to reach Steam. steam-user reconnects itself once logged on. */
async function connectForever(delayMs = 15_000) {
  for (let attempt = 1; ; attempt++) {
    log(`Connecting to Steam (anonymous, WebSocket), attempt ${attempt}…`);
    try {
      await pics.connect();
      log("Steam connected");
      return;
    } catch (error) {
      log(`Steam connection failed: ${error.message} — retrying in ${delayMs / 1000}s`);
      // connect() caches the client on failure; clear it so the next try is clean.
      try {
        pics.disconnect();
      } catch {
        // nothing to tear down
      }
      await new Promise((r) => setTimeout(r, delayMs));
      delayMs = Math.min(delayMs * 2, 300_000);
    }
  }
}

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => {
    log(`${signal} — shutting down`);
    shutdown(0);
  });
}

main().catch((error) => {
  log(`Fatal: ${error.stack ?? error}`);
  process.exit(1);
});
