// High-level depot access: request code -> CDN -> decode -> decrypt names.
import { ManifestProvider } from "./provider.js";
import { downloadManifest } from "./cdn.js";
import { decodeManifest, decryptFilenames } from "./manifest.js";
import { diffManifests } from "./diff.js";

/**
 * Download and decode one depot manifest.
 * Retries once with a fresh request code when the CDN rejects an expired code.
 * @returns {Promise<object>} decoded manifest, filenames decrypted when a key is known
 */
export async function fetchDepotManifest(
  { depotId, manifestId, keys = {}, provider, serverHost },
  { fetchImpl = fetch, attempts = 2 } = {}
) {
  const requestCodeProvider = provider ?? new ManifestProvider("");
  if (!requestCodeProvider.enabled) throw new Error("No manifest provider configured");
  let lastError;
  for (let attempt = 0; attempt < attempts; attempt++) {
    const requestCode = await requestCodeProvider.getRequestCode(manifestId);
    try {
      const raw = await downloadManifest({ depotId, manifestId, requestCode, serverHost }, { fetchImpl });
      return decryptFilenames(decodeManifest(raw), keys);
    } catch (error) {
      lastError = error;
      // 403/404 usually means the request code expired or the depot is not public.
      if (attempt === attempts - 1 || (error.status !== 403 && error.status !== 404)) break;
    }
  }
  throw lastError;
}

/**
 * Compare two depot snapshots ({ depotId: manifestId }) and diff every changed
 * depot's manifests, biggest depots first.
 * @returns {Promise<{diffs: Array, changedDepots: number, skipped: number}>}
 */
export async function compareDepotSets(
  { oldDepots, newDepots, depotSizes = {}, provider, keys = {}, limit = 6 },
  options = {}
) {
  const changed = [];
  for (const [depotId, newManifest] of Object.entries(newDepots ?? {})) {
    const oldManifest = oldDepots?.[depotId];
    if (!oldManifest || oldManifest === newManifest) continue;
    changed.push({ depotId, oldManifest, newManifest, size: depotSizes[depotId] ?? 0 });
  }
  changed.sort((a, b) => b.size - a.size);

  const diffs = [];
  for (const entry of changed.slice(0, limit)) {
    try {
      const oldM = await fetchDepotManifest({ depotId: entry.depotId, manifestId: entry.oldManifest, keys, provider }, options);
      const newM = await fetchDepotManifest({ depotId: entry.depotId, manifestId: entry.newManifest, keys, provider }, options);
      diffs.push({
        ...diffManifests(oldM, newM),
        depotId: entry.depotId,
        oldManifest: entry.oldManifest,
        newManifest: entry.newManifest,
        decrypted: newM.files.every((f) => !f.pathEncrypted),
      });
    } catch (error) {
      diffs.push({
        depotId: entry.depotId,
        oldManifest: entry.oldManifest,
        newManifest: entry.newManifest,
        error: String(error.message ?? error),
        added: [],
        removed: [],
        changed: [],
        unchanged: 0,
        sizeDelta: 0,
        decrypted: false,
      });
    }
  }
  return { diffs, changedDepots: changed.length, skipped: Math.max(0, changed.length - limit) };
}
