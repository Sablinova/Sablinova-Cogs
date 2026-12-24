// Depot decryption keys: needed to turn encrypted manifest filenames back
// into real paths. Sources, lowest priority first:
//   1. STEAM_DEPOT_KEYS_URL - {"<depotId>": "<hex>"} JSON (default: api.993499094.xyz),
//      cached on disk. The list has ~240k entries, so it is never fully parsed
//      into memory: lookups read the cached file on demand and keep only the
//      keys actually used (matters on small game panels with a 100 MB RAM cap).
//   2. a JSON keys file: { "<depotId>": "<hex>" }
//   3. STEAM_DEPOT_KEYS env: "<depotId>:<hex>,<depotId>:<hex>"
import fs from "node:fs";
import path from "node:path";

const KEY_RE = /^[0-9a-f]{64}$/i;
const DEPOT_ID_RE = /^\d{1,20}$/;
const CACHE_TTL_MS = 24 * 60 * 60 * 1000;
export const DEFAULT_DEPOT_KEYS_URL = "https://api.993499094.xyz/depotkeys.json";

/** Validate and normalise a depot key pair. Throws a user-facing Error. */
export function normalizeDepotKey(depotId, key) {
  const id = String(depotId ?? "").trim();
  const value = String(key ?? "").trim().toLowerCase();
  if (!DEPOT_ID_RE.test(id)) throw new Error("Depot id must be a number");
  if (!KEY_RE.test(value)) throw new Error("Depot key must be exactly 64 hex characters");
  return { depotId: id, key: value };
}

/** Read a local {"<depotId>": "<hex>"} file, tolerating a missing file. */
export function readLocalKeysFile(filePath) {
  if (!filePath || !fs.existsSync(filePath)) return {};
  let parsed;
  try {
    parsed = JSON.parse(fs.readFileSync(filePath, "utf8"));
  } catch (error) {
    throw new Error(`${path.basename(filePath)} is not valid JSON: ${error.message}`);
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error(`${path.basename(filePath)} must contain a JSON object`);
  }
  return parsed;
}

function writeJsonAtomic(filePath, value) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const tmp = `${filePath}.tmp-${process.pid}-${Date.now()}-${Math.random()
    .toString(36)
    .slice(2, 8)}`;
  try {
    fs.writeFileSync(tmp, `${JSON.stringify(value, null, 2)}\n`);
    fs.renameSync(tmp, filePath);
  } catch (error) {
    try {
      fs.unlinkSync(tmp);
    } catch {
      // already gone
    }
    throw error;
  }
}

function writeLocalKeysFile(filePath, keys) {
  writeJsonAtomic(filePath, keys);
}

/** Add/replace a key in the local file. Returns {depotId, key, replaced}. */
export function setLocalDepotKey(filePath, depotId, key) {
  const normalized = normalizeDepotKey(depotId, key);
  const existing = readLocalKeysFile(filePath);
  const replaced = Object.prototype.hasOwnProperty.call(existing, normalized.depotId);
  existing[normalized.depotId] = normalized.key;
  writeLocalKeysFile(filePath, existing);
  return { ...normalized, replaced };
}

/** Add/replace several keys in the local file atomically. */
export function setLocalDepotKeys(filePath, entries) {
  if (!entries || typeof entries !== "object" || Array.isArray(entries)) {
    throw new Error("keys must be an object mapping depot ids to 64-hex keys");
  }
  const pairs = Object.entries(entries).map(([depotId, key]) => normalizeDepotKey(depotId, key));
  if (pairs.length === 0) throw new Error("No depot keys given");
  const existing = readLocalKeysFile(filePath);
  let added = 0;
  let replaced = 0;
  let unchanged = 0;
  for (const { depotId, key } of pairs) {
    const had = Object.prototype.hasOwnProperty.call(existing, depotId);
    if (had && String(existing[depotId]).toLowerCase() === key) {
      unchanged += 1;
      continue;
    }
    existing[depotId] = key;
    if (had) replaced += 1;
    else added += 1;
  }
  if (added || replaced) writeLocalKeysFile(filePath, existing);
  return { added, replaced, unchanged, saved: added + replaced };
}

/** Remove a key from the local file. Returns {depotId, removed}. */
export function removeLocalDepotKey(filePath, depotId) {
  const id = String(depotId ?? "").trim();
  if (!DEPOT_ID_RE.test(id)) throw new Error("Depot id must be a number");
  const existing = readLocalKeysFile(filePath);
  const removed = Object.prototype.hasOwnProperty.call(existing, id);
  if (removed) {
    delete existing[id];
    writeLocalKeysFile(filePath, existing);
  }
  return { depotId: id, removed };
}

/** Sanitise a human-readable origin label stored next to local keys. */
export function sanitizeKeyOrigin(value, fallback = "local file") {
  const text = String(value ?? "")
    .replace(/[\u0000-\u001f\u007f]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  return (text || fallback).slice(0, 80);
}

/** Read per-depot origin metadata ({"<depotId>": "manual (owner)"}). */
export function readKeyOrigins(filePath) {
  if (!filePath || !fs.existsSync(filePath)) return {};
  let parsed;
  try {
    parsed = JSON.parse(fs.readFileSync(filePath, "utf8"));
  } catch (error) {
    throw new Error(`${path.basename(filePath)} is not valid JSON: ${error.message}`);
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error(`${path.basename(filePath)} must contain a JSON object`);
  }
  const origins = {};
  for (const [depotId, origin] of Object.entries(parsed)) {
    if (DEPOT_ID_RE.test(depotId) && typeof origin === "string") {
      origins[depotId] = sanitizeKeyOrigin(origin);
    }
  }
  return origins;
}

/** Merge origin labels for saved keys into the metadata file. */
export function updateKeyOrigins(filePath, entries, fallback = "local file") {
  const existing = readKeyOrigins(filePath);
  let changed = false;
  for (const [depotId, origin] of Object.entries(entries ?? {})) {
    const id = String(depotId ?? "").trim();
    if (!DEPOT_ID_RE.test(id)) continue;
    const label = sanitizeKeyOrigin(origin, fallback);
    if (existing[id] !== label) {
      existing[id] = label;
      changed = true;
    }
  }
  if (changed) writeJsonAtomic(filePath, existing);
  return existing;
}

/** Remove origin metadata for a deleted local key. */
export function removeKeyOrigin(filePath, depotId) {
  const id = String(depotId ?? "").trim();
  if (!DEPOT_ID_RE.test(id)) return false;
  const existing = readKeyOrigins(filePath);
  if (!Object.prototype.hasOwnProperty.call(existing, id)) return false;
  delete existing[id];
  writeJsonAtomic(filePath, existing);
  return true;
}

/** Keep only well-formed entries of a {"<depotId>": "<hex>"} object. */
export function parseDepotKeysJson(parsed) {
  const keys = {};
  for (const [depotId, key] of Object.entries(parsed ?? {})) {
    if (/^\d+$/.test(depotId) && typeof key === "string" && KEY_RE.test(key)) {
      keys[depotId] = key.toLowerCase();
    }
  }
  return keys;
}

export function depotKeysFromEnv(value) {
  const keys = {};
  for (const pair of (value ?? "").split(",")) {
    const [id, key] = pair.split(":").map((s) => s?.trim());
    if (id && key && /^\d+$/.test(id) && KEY_RE.test(key)) keys[id] = key.toLowerCase();
  }
  return keys;
}

/**
 * Object that serves keys from layered sources and falls back to the cached
 * JSON file per depot id. The file text is read, searched and released per
 * miss, so it never stays in memory.
 *
 * Precedence: live local saves > STEAM_DEPOT_KEYS > depotkeys.local.json >
 * downloaded public list > cached public list.
 */
function createKeyLookup({ cacheFile, envKeys = {}, fileKeys = {}, remoteKeys = {} }) {
  const has = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
  const live = {};
  const cacheHits = {};

  function readCache(depot) {
    if (has(cacheHits, depot)) return cacheHits[depot];
    if (!cacheFile) return undefined;
    let text;
    try {
      text = fs.readFileSync(cacheFile, "utf8");
    } catch {
      return undefined;
    }
    const match = text.match(new RegExp(`"${depot}"\\s*:\\s*"([0-9a-fA-F]{64})"`));
    if (!match) {
      cacheHits[depot] = undefined;
      return undefined;
    }
    const value = match[1].toLowerCase();
    cacheHits[depot] = value;
    return value;
  }

  function getKey(depot) {
    if (has(live, depot)) return live[depot];
    if (has(envKeys, depot)) return envKeys[depot];
    if (has(fileKeys, depot)) return fileKeys[depot];
    if (has(remoteKeys, depot)) return remoteKeys[depot];
    return readCache(depot);
  }

  /** Which layer supplied a depot key: env, file, remote, or null. */
  function layerOf(depotInput) {
    const depot = String(depotInput ?? "");
    if (!/^\d+$/.test(depot)) return null;
    if (has(live, depot)) return "file";
    if (has(envKeys, depot)) return "env";
    if (has(fileKeys, depot)) return "file";
    if (has(remoteKeys, depot)) return "remote";
    if (readCache(depot) !== undefined) return "remote";
    return null;
  }

  const keys = new Proxy(
    {},
    {
      get(_target, prop) {
        if (typeof prop !== "string" || !/^\d+$/.test(prop)) return undefined;
        return getKey(prop);
      },
      set(_target, prop, value) {
        if (typeof prop !== "string" || !/^\d+$/.test(prop)) return false;
        if (value === undefined || value === null) {
          delete live[prop];
          delete fileKeys[prop];
        } else {
          live[prop] = String(value);
        }
        return true;
      },
      deleteProperty(_target, prop) {
        if (typeof prop !== "string") return false;
        delete live[prop];
        // The server deletes the key from depotkeys.local.json; do not let the
        // stale startup copy hide a public/env fallback after deletion.
        delete fileKeys[prop];
        return true;
      },
      has(_target, prop) {
        return (
          typeof prop === "string" && /^\d+$/.test(prop) && getKey(prop) !== undefined
        );
      },
    }
  );
  // @DarKnight594: Claude (stupid AI) originally made readCache() call fs.readFileSync(18MB)
  // synchronously for EVERY depot in GET /keys, blowing past V8's 2 GB heap on -dkeys.
  // Batch-preload all missing depots from one single read instead.
  function preload(depots) {
    if (!cacheFile || !Array.isArray(depots) || depots.length === 0) return;
    const missing = [];
    for (const raw of depots) {
      const d = String(raw ?? "").trim();
      if (!/^\d+$/.test(d)) continue;
      if (has(cacheHits, d) || has(live, d) || has(envKeys, d) || has(fileKeys, d) || has(remoteKeys, d)) continue;
      missing.push(d);
    }
    if (missing.length === 0) return;
    let text;
    try {
      text = fs.readFileSync(cacheFile, "utf8");
    } catch {
      return;
    }
    for (const d of missing) {
      const match = text.match(new RegExp(`"${d}"\\s*:\\s*"([0-9a-fA-F]{64})"`));
      cacheHits[d] = match ? match[1].toLowerCase() : undefined;
    }
  }

  return { keys, layerOf, preload };
}

async function ensureRemoteDepotKeys(url, cacheFile, warn, fetchImpl) {
  if (cacheFile && fs.existsSync(cacheFile)) {
    const age = Date.now() - fs.statSync(cacheFile).mtimeMs;
    if (age < CACHE_TTL_MS) return { source: "cache" };
  }
  try {
    const res = await fetchImpl(url, { signal: AbortSignal.timeout(120_000) });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const text = await res.text();
    const parsed = JSON.parse(text); // validate before caching
    if (cacheFile) {
      fs.mkdirSync(path.dirname(cacheFile), { recursive: true });
      fs.writeFileSync(cacheFile, text);
      return { source: "remote" };
    }
    return { source: "remote", parsed };
  } catch (error) {
    warn(`Could not download depot keys from ${url}: ${error.message}`);
    if (cacheFile && fs.existsSync(cacheFile)) return { source: "stale cache" };
    return { source: null };
  }
}

/**
 * Collect depot keys from all configured sources. Specific sources (env, file)
 * override the shared remote list.
 * @returns {Promise<{keys: Record<string,string>, sources: string[]}>}
 */
export async function loadDepotKeys(
  { env = process.env, keysFile, cacheFile, keysUrl = DEFAULT_DEPOT_KEYS_URL, fetchImpl = fetch, warn = () => {} } = {}
) {
  const sources = [];
  let remoteKeys = {};
  let remoteSource = null;

  if (keysUrl) {
    const remote = await ensureRemoteDepotKeys(keysUrl, cacheFile, warn, fetchImpl);
    remoteSource = remote.source;
    if (remote.source) sources.push(`depotkeys.json (${remote.source})`);
    if (remote.parsed) remoteKeys = parseDepotKeysJson(remote.parsed);
  }

  let fileKeys = {};
  if (keysFile && fs.existsSync(keysFile)) {
    try {
      fileKeys = parseDepotKeysJson(JSON.parse(fs.readFileSync(keysFile, "utf8")));
      if (Object.keys(fileKeys).length > 0) sources.push(path.basename(keysFile));
    } catch (e) {
      warn(`Could not read depot keys file ${keysFile}: ${e.message}`);
    }
  }

  const envKeys = depotKeysFromEnv(env.STEAM_DEPOT_KEYS);
  if (Object.keys(envKeys).length > 0) sources.push("env");

  const { keys, layerOf, preload } = createKeyLookup({
    cacheFile: keysUrl ? cacheFile : undefined,
    envKeys,
    fileKeys,
    remoteKeys,
  });
  return { keys, layerOf, preload, remoteSource, sources };
}
