// Steam app info: build id, branches and depot manifests, from PICS.
let activePicsClient = null;

/** The process-wide PICS client, used when a caller does not pass one. */
export function setActivePics(client) {
  activePicsClient = client;
}

/** Normalize a Steam app_info object (PICS appinfo) into our shape. */
export function extractAppInfo(app, appid) {
  const branches = app?.depots?.branches ?? {};
  const depots = {};
  for (const [id, depot] of Object.entries(app?.depots ?? {})) {
    if (!/^\d+$/.test(id) || !depot || typeof depot !== "object") continue;
    const pub = depot.manifests?.public;
    const manifestId = typeof pub === "object" ? pub?.gid : pub;
    depots[id] = {
      manifestId: manifestId ? String(manifestId) : "",
      size: Number((typeof pub === "object" ? pub?.size : 0) ?? 0),
      oslist: String(depot.config?.oslist ?? ""),
      language: String(depot.config?.language ?? ""),
      dlcAppId: depot.dlcappid ? String(depot.dlcappid) : "",
      // Shared runtimes/redistributables come from another app.
      shared: depot.sharedinstall === "1" || Boolean(depot.depotfromapp),
    };
  }
  const dlcIds = String(app?.extended?.listofdlc ?? "")
    .split(",")
    .map((s) => s.trim())
    .filter((s) => /^\d+$/.test(s));
  return {
    appid: String(appid),
    name: app?.common?.name ?? `App ${appid}`,
    buildId: String(branches.public?.buildid ?? ""),
    buildTime: Number(branches.public?.timeupdated ?? 0),
    branches: Object.fromEntries(
      Object.entries(branches).map(([name, b]) => [name, { buildId: String(b?.buildid ?? ""), time: Number(b?.timeupdated ?? 0) }])
    ),
    depots,
    dlcIds,
  };
}

/**
 * Fetch app info for an appid from PICS (Steam's product info feed).
 * @returns {Promise<{appid: string, name: string, buildId: string, buildTime: number, branches: object, depots: object}>}
 */
export async function fetchAppInfo(appid, { pics = null } = {}) {
  const client = pics ?? activePicsClient;
  if (!client) throw new Error("App info needs a PICS connection to Steam (steam-user)");
  return client.getAppInfo(appid);
}

/**
 * Pick depots worth diffing: Windows-compatible, biggest first, excluding
 * redistributable-style shared depots.
 */
export function selectDiffDepots(depots, { limit = 6 } = {}) {
  return Object.entries(depots)
    .filter(([, d]) => !d.oslist || d.oslist.split(",").some((os) => os.trim() === "windows"))
    .sort((a, b) => b[1].size - a[1].size)
    .slice(0, limit);
}
