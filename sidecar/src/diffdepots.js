// Diff two decoded depot manifests, file by file.
//
// A file counts as modified when its content hash or its size differs. The
// size shown is the signed change to the file itself, which is what SteamDB's
// "changed files" panel reports.
import { fileKey, displayPath } from "./steam/diff.js";
import { fetchDepotManifest } from "./steam/depot.js";

/** Field names are snake_case so the Python side can use them unchanged. */
export function diffManifestFiles(oldManifest, newManifest) {
  const oldFiles = new Map();
  for (const file of oldManifest.files) {
    if (file.isDirectory) continue;
    oldFiles.set(fileKey(file), file);
  }

  const added = [];
  const changed = [];
  const newKeys = new Set();
  let unchanged = 0;
  let sizeDelta = 0;

  for (const file of newManifest.files) {
    if (file.isDirectory) continue;
    const key = fileKey(file);
    newKeys.add(key);
    const previous = oldFiles.get(key);
    if (!previous) {
      added.push({ path: displayPath(file), size: file.size });
      sizeDelta += file.size;
    } else if (previous.shaContent !== file.shaContent || previous.size !== file.size) {
      changed.push({ path: displayPath(file), old_size: previous.size, size: file.size });
      sizeDelta += file.size - previous.size;
    } else {
      unchanged += 1;
    }
  }

  const removed = [];
  for (const [key, file] of oldFiles) {
    if (newKeys.has(key)) continue;
    removed.push({ path: displayPath(file), size: file.size });
    sizeDelta -= file.size;
  }

  added.sort((a, b) => b.size - a.size);
  removed.sort((a, b) => b.size - a.size);
  changed.sort((a, b) => Math.abs(b.size - b.old_size) - Math.abs(a.size - a.old_size));

  return {
    added,
    removed,
    changed,
    unchanged,
    size_delta: sizeDelta,
    file_count: added.length + changed.length + unchanged,
  };
}

/**
 * Download and diff every depot whose manifest id moved, biggest depots first.
 */
export async function diffDepots({ appid, depots, keys, provider, limit = 6, log = () => {} }) {
  const pending = (depots ?? [])
    .filter((d) => d && d.depot_id && d.new && (!d.old || d.old !== d.new))
    .map((d) => ({ ...d, size: Number(d.size ?? 0) }))
    .sort((a, b) => b.size - a.size);

  const diffs = [];
  for (const entry of pending.slice(0, limit)) {
    const base = {
      depot_id: String(entry.depot_id),
      old_manifest: String(entry.old || ""),
      new_manifest: String(entry.new),
    };
    try {
      const oldManifest = entry.old
        ? await fetchDepotManifest({
            depotId: entry.depot_id, manifestId: entry.old, keys, provider,
          })
        : { files: [] };
      const newManifest = await fetchDepotManifest({
        depotId: entry.depot_id, manifestId: entry.new, keys, provider,
      });
      const diff = diffManifestFiles(oldManifest, newManifest);
      const decrypted = newManifest.files.every((f) => !f.pathEncrypted);
      diffs.push({ ...diff, ...base, decrypted });
      log(
        `diff ${appid} depot ${entry.depot_id}: +${diff.added.length} ` +
          `-${diff.removed.length} ~${diff.changed.length}` +
          (decrypted ? "" : " (names encrypted)")
      );
    } catch (error) {
      const message = String(error?.message ?? error);
      log(`diff ${appid} depot ${entry.depot_id} failed: ${message}`);
      diffs.push({
        ...base, added: [], removed: [], changed: [],
        unchanged: 0, size_delta: 0, decrypted: false, error: message,
      });
    }
  }

  const skipped = Math.max(0, pending.length - limit);
  if (skipped && diffs.length) diffs[0].skipped_depots = skipped;
  return diffs;
}
