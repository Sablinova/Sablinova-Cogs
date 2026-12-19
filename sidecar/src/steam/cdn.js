// Steam content-server access: server discovery and depot manifest download.
const DIRECTORY_URL =
  "https://api.steampowered.com/IContentServerDirectoryService/GetServersForSteamPipe/v1/?cellid=0&max_servers=20";

let cachedServers = null;
let cachedAt = 0;
const SERVER_TTL_MS = 10 * 60 * 1000;

function serverRank(server) {
  const type = (server.type ?? "").toUpperCase();
  if (type === "CDN") return 0;
  if (type === "STEAMCACHE") return 1;
  return 2;
}

/**
 * Content server hostnames, best first (deduplicated).
 * @returns {Promise<string[]>}
 */
export async function getContentServers({ fetchImpl = fetch } = {}) {
  if (cachedServers && Date.now() - cachedAt < SERVER_TTL_MS) return cachedServers;
  const res = await fetchImpl(DIRECTORY_URL, { signal: AbortSignal.timeout(15_000) });
  if (!res.ok) throw new Error(`Content server directory responded ${res.status}`);
  const body = await res.json();
  const servers = body?.response?.servers ?? [];
  if (servers.length === 0) throw new Error("No Steam content servers returned");
  const byHost = new Map();
  for (const server of servers) {
    if (server.host && !byHost.has(server.host)) byHost.set(server.host, server);
  }
  cachedServers = [...byHost.values()].sort((a, b) => serverRank(a) - serverRank(b)).map((s) => s.host);
  cachedAt = Date.now();
  return cachedServers;
}

/** First preferred content server hostname. */
export async function getContentServer(options) {
  return (await getContentServers(options))[0] ?? null;
}

/**
 * Download a depot manifest (zip-wrapped protobuf) from the Steam CDN.
 * Tries other content servers when a node is unreachable or serves a bad certificate.
 * @returns {Promise<Buffer>} raw response body
 */
export async function downloadManifest(
  { depotId, manifestId, requestCode, serverHost },
  { fetchImpl = fetch, timeoutMs = 60_000 } = {}
) {
  const hosts = serverHost ? [serverHost] : await getContentServers({ fetchImpl });
  let lastError;
  for (const host of hosts.slice(0, 8)) {
    const url = `https://${host}/depot/${depotId}/manifest/${manifestId}/5/${requestCode}`;
    try {
      const res = await fetchImpl(url, {
        headers: { Accept: "application/octet-stream" },
        signal: AbortSignal.timeout(timeoutMs),
      });
      if (!res.ok) {
        const err = new Error(`Manifest download failed: HTTP ${res.status} (depot ${depotId}, manifest ${manifestId})`);
        err.status = res.status;
        throw err;
      }
      return Buffer.from(await res.arrayBuffer());
    } catch (error) {
      lastError = error;
      // An HTTP error (expired request code, unknown manifest) won't improve on another host.
      if (error.status) break;
    }
  }
  throw lastError ?? new Error("No Steam content server available");
}
