import test from "node:test";
import assert from "node:assert/strict";
import { diffManifestFiles } from "../src/diffdepots.js";

const MiB = 1048576;
const file = (path, size, content, extra = {}) => ({
  path, pathEncrypted: false, encryptedName: "", shaFilename: "sha-" + path,
  size, flags: 0, shaContent: content, chunks: [], linktarget: "",
  isDirectory: false, ...extra,
});

test("added, removed, modified, unchanged — and directories ignored", () => {
  const before = { files: [
    file("game/pak01.vpk", 58 * MiB, "v1"),
    file("game/keep.dll", MiB, "same"),
    file("game/gone.dat", 2 * MiB, "x"),
    { ...file("game/maps/", 0, ""), isDirectory: true, flags: 64 },
  ]};
  const after = { files: [
    file("game/pak01.vpk", 58 * MiB + 3072, "v2"),
    file("game/keep.dll", MiB, "same"),
    file("game/maps/new.vmap", 48 * MiB, "n"),
    { ...file("game/maps/", 0, ""), isDirectory: true, flags: 64 },
  ]};
  const d = diffManifestFiles(before, after);
  assert.deepEqual(d.added.map(f => f.path), ["game/maps/new.vmap"]);
  assert.deepEqual(d.removed.map(f => f.path), ["game/gone.dat"]);
  assert.deepEqual(d.changed.map(f => f.path), ["game/pak01.vpk"]);
  assert.equal(d.changed[0].old_size, 58 * MiB);
  assert.equal(d.changed[0].size, 58 * MiB + 3072);
  assert.equal(d.unchanged, 1);
  assert.equal(d.size_delta, 48 * MiB - 2 * MiB + 3072);
  assert.equal(d.changed[0].changed_bytes, undefined, "no download column any more");
});

test("same size but different content still counts as modified", () => {
  const before = { files: [file("thumbs.dat", 2 * MiB, "a")] };
  const after  = { files: [file("thumbs.dat", 2 * MiB, "b")] };
  const d = diffManifestFiles(before, after);
  assert.equal(d.changed.length, 1);
  assert.equal(d.size_delta, 0);
});

test("encrypted names fall back to the name hash so counts stay right", () => {
  const enc = (sha, size, content) => ({ ...file("", size, content), pathEncrypted: true, shaFilename: sha });
  const before = { files: [enc("aaaa111122223333", MiB, "x"), enc("bbbb", MiB, "y")] };
  const after  = { files: [enc("aaaa111122223333", MiB, "z"), enc("cccc", MiB, "w")] };
  const d = diffManifestFiles(before, after);
  assert.equal(d.changed.length, 1);
  assert.equal(d.added.length, 1);
  assert.equal(d.removed.length, 1);
  assert.match(d.changed[0].path, /^<encrypted:/);
});

test("modified files ordered by how much the size moved", () => {
  const before = { files: [file("a", 10 * MiB, "1"), file("b", 10 * MiB, "1")] };
  const after  = { files: [file("a", 11 * MiB, "2"), file("b", 30 * MiB, "2")] };
  const d = diffManifestFiles(before, after);
  assert.deepEqual(d.changed.map(f => f.path), ["b", "a"]);
});
