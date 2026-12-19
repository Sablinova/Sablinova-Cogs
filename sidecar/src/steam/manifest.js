// Decode Steam depot manifests.
//
// The CDN serves a zip archive whose single entry holds a protobuf manifest.
// The container is a sequence of sections, each: [uint32 magic][int32 length][protobuf]
// followed by an end-of-manifest magic (see SteamKit's DepotManifest):
//
//   0x71F617D0 payload     ContentManifestPayload { repeated FileMapping mappings = 1; }
//   0x1F4812BE metadata    ContentManifestMetadata { depot_id = 1; gid_manifest = 2;
//                          creation_time = 3; filenames_encrypted = 4; cb_disk_original = 5;
//                          cb_disk_compressed = 6; unique_chunks = 7; crc_encrypted = 8; }
//   0x1B81B817 signature   ContentManifestSignature { bytes signature = 1; }
//   0x32C415AB end
//
// FileMapping { string filename = 1; uint64 size = 2; uint32 flags = 3;
//               bytes sha_filename = 4; bytes sha_content = 5;
//               repeated ChunkData chunks = 6; string linktarget = 7; }
//
// Encrypted filenames are base64 blobs: [16-byte IV block][AES-256-CBC data].
// The IV is the AES-ECB decryption of the first block; the rest is CBC with
// PKCS7 padding, and the plaintext is NUL-terminated.
import { createDecipheriv } from "node:crypto";
import { parseMessage, first, all } from "./protobuf.js";
import { unzip } from "./zip.js";

export const FILE_FLAG_DIRECTORY = 64;

const MAGIC = {
  PAYLOAD: 0x71f617d0,
  METADATA: 0x1f4812be,
  SIGNATURE: 0x1b81b817,
  END: 0x32c415ab,
};

/**
 * Split a manifest container into its sections.
 * @returns {Array<{magic: number, data: Buffer}>|null} null when the buffer is not sectioned
 */
export function splitSections(buf) {
  const sections = [];
  let pos = 0;
  while (pos + 4 <= buf.length) {
    const magic = buf.readUInt32LE(pos);
    if (magic === MAGIC.END) return sections.length > 0 ? sections : null;
    if (pos + 8 > buf.length) return null;
    const len = buf.readInt32LE(pos + 4);
    if (len < 0 || pos + 8 + len > buf.length) return null;
    sections.push({ magic, data: buf.subarray(pos + 8, pos + 8 + len) });
    pos += 8 + len;
  }
  return sections.length > 0 && pos === buf.length ? sections : null;
}

function parseMetadata(fields, meta) {
  const depotId = first(fields, 1);
  const gid = first(fields, 2);
  if (!depotId || depotId.wire !== 0 || !gid || gid.wire !== 0) return;
  meta.depotId = String(depotId.value);
  meta.manifestId = String(gid.value);
  meta.creationTime = Number(first(fields, 3)?.value ?? 0);
  meta.filenamesEncrypted = Boolean(first(fields, 4)?.value ?? 0);
  meta.totalSize = Number(first(fields, 5)?.value ?? 0);
}

function parsePayload(fields, files, filenamesEncrypted) {
  for (const mappingField of all(fields, 1)) {
    if (mappingField.wire !== 2) continue;
    let mapping;
    try {
      mapping = parseMessage(mappingField.data);
    } catch {
      return false; // not a FileMapping list
    }
    const flags = Number(first(mapping, 3)?.value ?? 0);
    const rawPath = first(mapping, 1);
    const pathBuffer = rawPath?.data ?? Buffer.alloc(0);
    const pathEncrypted = filenamesEncrypted || rawPath?.wire !== 2 || !isPrintable(pathBuffer);
    files.push({
      path: pathEncrypted ? "" : pathBuffer.toString("utf8"),
      pathEncrypted,
      // Base64 blob of the encrypted name, kept for later decryption.
      encryptedName: pathEncrypted ? pathBuffer.toString("utf8") : "",
      // sha_filename identifies a file even when its name is encrypted.
      shaFilename: first(mapping, 4)?.data?.toString("hex") ?? "",
      size: Number(first(mapping, 2)?.value ?? 0),
      flags,
      shaContent: first(mapping, 5)?.data?.toString("hex") ?? "",
      chunks: all(mapping, 6).map((chunkField) => {
        const chunk = parseMessage(chunkField.data);
        return {
          sha: first(chunk, 1)?.data?.toString("hex") ?? "",
          offset: Number(first(chunk, 3)?.value ?? 0),
          cbOriginal: Number(first(chunk, 4)?.value ?? 0),
          cbCompressed: Number(first(chunk, 5)?.value ?? 0),
        };
      }),
      linktarget: first(mapping, 7)?.data?.toString("utf8") ?? "",
      isDirectory: (flags & FILE_FLAG_DIRECTORY) !== 0 || (!pathEncrypted && pathBuffer.toString("utf8").endsWith("/")),
    });
  }
  return true;
}

function isPrintable(buf) {
  if (buf.length === 0) return true;
  return [...buf].every((b) => b >= 32 || b === 9);
}

/**
 * Decrypt an encrypted manifest filename.
 * @param {string} encrypted base64 filename from the manifest
 * @param {Buffer} key 32-byte depot decryption key
 */
export function decryptFilename(encrypted, key) {
  const blob = Buffer.from(encrypted, "base64");
  if (blob.length < 32 || blob.length % 16 !== 0) throw new Error("Malformed encrypted filename");
  const ecb = createDecipheriv("aes-256-ecb", key, null);
  ecb.setAutoPadding(false);
  const iv = Buffer.concat([ecb.update(blob.subarray(0, 16)), ecb.final()]);
  const cbc = createDecipheriv("aes-256-cbc", key, iv);
  const plain = Buffer.concat([cbc.update(blob.subarray(16)), cbc.final()]);
  return plain.toString("utf8").replace(/\0+$/, "");
}

/** Attach decrypted paths where a depot key is available. Mutates and returns the manifest. */
export function decryptFilenames(manifest, keys) {
  const key = keys?.[manifest.depotId];
  if (!key) return manifest;
  const keyBuffer = Buffer.from(key, "hex");
  for (const file of manifest.files) {
    if (!file.pathEncrypted || !file.encryptedName) continue;
    if (!/^[A-Za-z0-9+/=\s]+$/.test(file.encryptedName)) continue;
    try {
      file.path = decryptFilename(file.encryptedName, keyBuffer);
      file.pathEncrypted = false;
    } catch {
      // Keep the encrypted marker for names that fail to decrypt.
    }
  }
  manifest.filenamesEncrypted = manifest.files.some((f) => f.pathEncrypted);
  return manifest;
}

/**
 * @param {Buffer} raw zip-wrapped manifest as served by the CDN
 * @returns {{depotId: string, manifestId: string, creationTime: number, filenamesEncrypted: boolean,
 *            totalSize: number, container: "plain"|"chunked", files: Array<object>}}
 */
export function decodeManifest(raw) {
  const entries = unzip(raw);
  if (entries.length === 0) throw new Error("Manifest archive is empty");
  return decodeManifestBuffer(entries[0].data);
}

/** Decode an already-unzipped manifest container. */
export function decodeManifestBuffer(buf) {

  const sections = splitSections(buf);
  const meta = { depotId: "0", manifestId: "0", creationTime: 0, filenamesEncrypted: false, totalSize: 0 };
  const files = [];

  if (sections) {
    // Metadata can come after the payload section, so read it first.
    for (const section of sections) {
      if (section.magic === MAGIC.METADATA) parseMetadata(parseMessage(section.data), meta);
    }
    for (const section of sections) {
      if (section.magic === MAGIC.PAYLOAD) parsePayload(parseMessage(section.data), files, meta.filenamesEncrypted);
    }
    return { ...meta, container: "chunked", files };
  }

  // Plain ContentManifest: field 1 payload, field 2 metadata.
  const top = parseMessage(buf);
  const metadata = first(top, 2);
  if (metadata?.wire === 2) parseMetadata(parseMessage(metadata.data), meta);
  const payload = first(top, 1);
  if (payload?.wire === 2) parsePayload(parseMessage(payload.data), files, meta.filenamesEncrypted);
  return { ...meta, container: "plain", files };
}
