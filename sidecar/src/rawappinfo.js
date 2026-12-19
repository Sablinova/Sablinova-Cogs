// Raw PICS appinfo, batched.
//
// The bot's own depot filtering (allowlists, blacklists, oslist, language,
// sub-DLC merging) reads Steam's appinfo structure directly, so this returns
// it untouched rather than the normalised shape appinfo.js produces.

/**
 * @param {import("./steam/pics.js").PicsClient} pics
 * @param {number[]} appids
 * @returns {Promise<Record<string, object>>} appid -> raw appinfo
 */
export async function rawAppInfo(pics, appids) {
  const wanted = [...new Set(appids.map(Number).filter((n) => Number.isFinite(n) && n > 0))];
  if (wanted.length === 0) return {};

  const out = {};
  const needToken = [];

  const first = await pics.productInfo(wanted);
  for (const appid of wanted) {
    const entry = first?.[appid];
    if (entry?.appinfo && !entry.missingToken) {
      out[String(appid)] = entry.appinfo;
    } else if (entry?.missingToken) {
      needToken.push(appid);
    }
  }

  // Some apps need an access token even for an anonymous session.
  for (const appid of needToken) {
    try {
      const token = await pics.accessToken(appid);
      if (!token) continue;
      const again = await pics.productInfo([{ appid, access_token: token }]);
      const entry = again?.[appid];
      if (entry?.appinfo && !entry.missingToken) out[String(appid)] = entry.appinfo;
    } catch {
      // Leave it out; the caller treats a missing app as "no data".
    }
  }

  return out;
}
