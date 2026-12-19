// Diff two decoded depot manifests.

/** Stable identity of a file: its path, or its name hash when encrypted. */
export function fileKey(file) {
  return file.pathEncrypted ? `sha:${file.shaFilename}` : file.path.toLowerCase();
}

export function displayPath(file) {
  if (!file.pathEncrypted && file.path) return file.path;
  const hash = file.shaFilename ? file.shaFilename.slice(0, 12) : "?";
  return `<encrypted:${hash}>`;
}

/**
 * @param {object} oldManifest decoded (and ideally decrypted) manifest
 * @param {object} newManifest
 * @returns {{added: Array, removed: Array, changed: Array, unchanged: number, sizeDelta: number}}
 */
export function diffManifests(oldManifest, newManifest) {
  const oldFiles = new Map();
  for (const file of oldManifest.files) {
    if (file.isDirectory) continue;
    oldFiles.set(fileKey(file), file);
  }
  const newKeys = new Set();
  const added = [];
  const changed = [];
  const unchangedFiles = [];
  let sizeDelta = 0;

  for (const file of newManifest.files) {
    if (file.isDirectory) continue;
    const key = fileKey(file);
    newKeys.add(key);
    const prev = oldFiles.get(key);
    if (!prev) {
      added.push({ path: displayPath(file), size: file.size });
      sizeDelta += file.size;
    } else if (prev.shaContent !== file.shaContent || prev.size !== file.size) {
      changed.push({ path: displayPath(file), oldSize: prev.size, size: file.size });
      sizeDelta += file.size - prev.size;
    } else {
      unchangedFiles.push(file);
    }
  }

  const removed = [];
  for (const [key, file] of oldFiles) {
    if (newKeys.has(key)) continue;
    removed.push({ path: displayPath(file), size: file.size });
    sizeDelta -= file.size;
  }

  const bySize = (a, b) => b.size - a.size;
  added.sort(bySize);
  removed.sort(bySize);
  changed.sort((a, b) => Math.abs(b.size - b.oldSize) - Math.abs(a.size - a.oldSize));
  return { added, removed, changed, unchanged: unchangedFiles.length, sizeDelta };
}

/** Shorten a path in the middle, keeping the file name: "bin64/.../CrimsonDesert.exe" */
export function shortenPath(path, max = 44) {
  if (path.length <= max) return path;
  const parts = path.split(/[\\/]/);
  const file = parts[parts.length - 1];
  if (file.length >= max - 1) return `\u2026${file.slice(-(max - 1))}`;
  const head = path.slice(0, max - file.length - 2);
  return `${head}\u2026/${file}`;
}

/**
 * Human-readable summary lines for a diff, capped: one file per line, compact.
 * @param {object} diff
 * @param {{limit?: number, maxPath?: number}} options
 */
export function summarizeDiff(diff, { limit = 15, maxPath = 44 } = {}) {
  const lines = [];
  const short = (p) => shortenPath(p, maxPath);
  for (const f of diff.added.slice(0, limit)) lines.push(`+ ${short(f.path)} ${formatBytes(f.size)}`);
  for (const f of diff.removed.slice(0, Math.max(0, limit - lines.length))) lines.push(`- ${short(f.path)} ${formatBytes(f.size)}`);
  for (const f of diff.changed.slice(0, Math.max(0, limit - lines.length))) {
    const before = formatBytes(f.oldSize);
    const after = formatBytes(f.size);
    lines.push(`~ ${short(f.path)} ${before === after ? before : `${before} \u2192 ${after}`}`);
  }
  const total = diff.added.length + diff.removed.length + diff.changed.length;
  if (total > lines.length) lines.push(`\u2026 and ${total - lines.length} more`);
  return lines;
}

export function formatBytes(bytes) {
  const abs = Math.abs(bytes);
  if (abs >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
  if (abs >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  if (abs >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

/** Full changelist as plain text, for file attachments. */
export function diffToText(diff, { header = "" } = {}) {
  const lines = [];
  if (header) lines.push(header, "");
  lines.push(`Added: ${diff.added.length}`, `Removed: ${diff.removed.length}`, `Modified: ${diff.changed.length}`, `Size delta: ${formatBytes(diff.sizeDelta)}`, "");
  if (diff.added.length) {
    lines.push("== Added ==");
    for (const f of diff.added) lines.push(`+ ${f.path} (${formatBytes(f.size)})`);
    lines.push("");
  }
  if (diff.removed.length) {
    lines.push("== Removed ==");
    for (const f of diff.removed) lines.push(`- ${f.path} (${formatBytes(f.size)})`);
    lines.push("");
  }
  if (diff.changed.length) {
    lines.push("== Modified ==");
    for (const f of diff.changed) lines.push(`~ ${f.path} (${formatBytes(f.oldSize)} -> ${formatBytes(f.size)})`);
  }
  return lines.join("\n");
}
