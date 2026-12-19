// PICS: Steam's product info feed over the Steam client network - the only
// app-info source. Gives fresh app info and real-time change notifications
// (changelists), anonymously. Needs the `steam-user` package; when it is
// missing or Steam is unreachable, updates pause until it reconnects.
import { extractAppInfo, setActivePics } from "./appinfo.js";

const DEFAULT_CHANGELIST_MS = 15_000;
const DEFAULT_CONNECT_TIMEOUT_MS = 60_000;

export class PicsClient {
  constructor({ log = () => {}, changelistIntervalMs = DEFAULT_CHANGELIST_MS, connectTimeoutMs = DEFAULT_CONNECT_TIMEOUT_MS } = {}) {
    this.log = log;
    this.changelistIntervalMs = changelistIntervalMs;
    this.connectTimeoutMs = connectTimeoutMs;
    this.user = null;
    this.connected = false;
    this.changeHandlers = [];
  }

  /** Log on anonymously to Steam. Resolves once the connection is ready. */
  async connect() {
    if (this.user) return this.connected;
    const { default: SteamUser } = await import("steam-user");
    const user = new SteamUser({ enablePicsCache: true, changelistUpdateInterval: this.changelistIntervalMs });
    this.user = user;
    user.on("changelist", (changenumber, apps) => {
      for (const appid of apps ?? []) this.emitChange(Number(appid));
    });
    // steam-user reconnects and re-logs in on its own; track the live state.
    user.on("loggedOn", () => {
      this.connected = true;
    });
    user.on("disconnected", (error) => {
      this.connected = false;
      this.log(`PICS disconnected${error ? `: ${error.message}` : ""}`);
    });
    user.on("error", (error) => this.log(`PICS error: ${error.message}`));
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("Steam connection timed out")), this.connectTimeoutMs);
      const onError = (error) => {
        clearTimeout(timer);
        reject(error);
      };
      user.once("error", onError);
      user.once("loggedOn", () => {
        clearTimeout(timer);
        user.removeListener("error", onError);
        this.connected = true;
        resolve();
      });
      user.logOn({ anonymous: true });
    });
    setActivePics(this);
    return this.connected;
  }

  /** Call `handler(appid)` whenever Steam reports that an app changed. */
  onAppChange(handler) {
    this.changeHandlers.push(handler);
  }

  emitChange(appid) {
    for (const handler of this.changeHandlers) {
      try {
        handler(appid);
      } catch (error) {
        this.log(`PICS change handler failed for ${appid}: ${error.message}`);
      }
    }
  }

  /** App info from PICS, in the same shape as fetchAppInfo (throws on failure). */
  async getAppInfo(appid) {
    if (!this.user || !this.connected) throw new Error("Not connected to Steam");
    let entry = (await this.productInfo([Number(appid)]))?.[appid];
    if (!entry?.appinfo) throw new Error(`No PICS data for ${appid}`);
    if (entry.missingToken) {
      // Some apps need an access token even anonymously; ask Steam for one.
      const token = await this.accessToken(Number(appid));
      if (!token) throw new Error(`PICS needs an access token for ${appid}`);
      entry = (await this.productInfo([{ appid: Number(appid), access_token: token }]))?.[appid];
      if (!entry?.appinfo || entry.missingToken) throw new Error(`PICS needs an access token for ${appid}`);
    }
    return extractAppInfo(entry.appinfo, appid);
  }

  productInfo(apps) {
    return new Promise((resolve, reject) => {
      this.user.getProductInfo(apps, [], false, (error, result) => (error ? reject(error) : resolve(result)));
    });
  }

  accessToken(appid) {
    return new Promise((resolve) => {
      this.user.getProductAccessToken([appid], [], (error, appTokens) => {
        resolve(error ? null : (appTokens?.[appid] ?? null));
      });
    });
  }

  disconnect() {
    this.connected = false;
    setActivePics(null);
    const user = this.user;
    this.user = null;
    try {
      user?.logOff();
    } catch {
      // already gone
    }
  }
}
