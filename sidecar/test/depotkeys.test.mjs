import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  loadDepotKeys,
  normalizeDepotKey,
  readKeyOrigins,
  removeKeyOrigin,
  removeLocalDepotKey,
  sanitizeKeyOrigin,
  setLocalDepotKey,
  setLocalDepotKeys,
  updateKeyOrigins,
} from "../src/steam/depotkeys.js";

const KEY_A = "a".repeat(64);
const KEY_B = "B".repeat(64);

const tmpFile = () =>
  path.join(fs.mkdtempSync(path.join(os.tmpdir(), "dw-keys-")), "depotkeys.local.json");

test("normalizeDepotKey validates and lowercases", () => {
  assert.deepEqual(normalizeDepotKey(" 3717071 ", KEY_B), {
    depotId: "3717071",
    key: "b".repeat(64),
  });
  assert.throws(() => normalizeDepotKey("abc", KEY_A), /Depot id must be a number/);
  assert.throws(() => normalizeDepotKey("3717071", "xyz"), /64 hex characters/);
  assert.throws(() => normalizeDepotKey("3717071", KEY_A.slice(0, 63)), /64 hex characters/);
});

test("setLocalDepotKey creates the file, merges, and replaces atomically", () => {
  const file = tmpFile();
  const first = setLocalDepotKey(file, "3717071", KEY_B);
  assert.deepEqual(first, {
    depotId: "3717071",
    key: "b".repeat(64),
    replaced: false,
  });
  assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), {
    "3717071": "b".repeat(64),
  });

  setLocalDepotKey(file, "3717072", KEY_A);
  const replaced = setLocalDepotKey(file, "3717071", KEY_A);
  assert.equal(replaced.replaced, true);
  assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), {
    "3717071": KEY_A,
    "3717072": KEY_A,
  });
  assert.equal(
    fs.readdirSync(path.dirname(file)).some((name) => name.includes(".tmp-")),
    false
  );
});

test("setLocalDepotKey rejects an invalid local file instead of clobbering it", () => {
  const file = tmpFile();
  fs.writeFileSync(file, "not json");
  assert.throws(() => setLocalDepotKey(file, "3717071", KEY_A), /not valid JSON/);
  assert.equal(fs.readFileSync(file, "utf8"), "not json");

  fs.writeFileSync(file, "[]");
  assert.throws(() => setLocalDepotKey(file, "3717071", KEY_A), /JSON object/);
});

test("setLocalDepotKeys merges a batch atomically and reports changes", () => {
  const file = tmpFile();
  setLocalDepotKey(file, "3717071", KEY_A);

  const first = setLocalDepotKeys(file, {
    "3717071": KEY_A, // unchanged
    "3717072": KEY_B, // added
    "3717073": KEY_A.toUpperCase(), // added, normalised
  });
  assert.deepEqual(first, { added: 2, replaced: 0, unchanged: 1, saved: 2 });
  assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), {
    "3717071": KEY_A,
    "3717072": "b".repeat(64),
    "3717073": KEY_A,
  });

  const second = setLocalDepotKeys(file, { "3717071": KEY_B });
  assert.deepEqual(second, { added: 0, replaced: 1, unchanged: 0, saved: 1 });

  const noop = setLocalDepotKeys(file, { "3717072": KEY_B });
  assert.deepEqual(noop, { added: 0, replaced: 0, unchanged: 1, saved: 0 });
});

test("setLocalDepotKeys validates the whole batch before writing", () => {
  const file = tmpFile();
  setLocalDepotKey(file, "3717071", KEY_A);
  assert.throws(
    () => setLocalDepotKeys(file, { "3717072": KEY_B, "3717073": "bad" }),
    /64 hex characters/
  );
  assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), {
    "3717071": KEY_A,
  });
  assert.throws(() => setLocalDepotKeys(file, {}), /No depot keys given/);
  assert.throws(() => setLocalDepotKeys(file, []), /keys must be an object/);
});

test("removeLocalDepotKey removes only the requested depot", () => {
  const file = tmpFile();
  setLocalDepotKey(file, "3717071", KEY_A);
  setLocalDepotKey(file, "3717072", KEY_B);

  assert.deepEqual(removeLocalDepotKey(file, "3717071"), {
    depotId: "3717071",
    removed: true,
  });
  assert.equal(removeLocalDepotKey(file, "3717071").removed, false);
  assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), {
    "3717072": "b".repeat(64),
  });
  assert.throws(() => removeLocalDepotKey(file, "bad"), /Depot id must be a number/);
});

test("key origin metadata records, updates, and removes per depot", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "dw-origins-"));
  const file = path.join(dir, "depotkeys.origins.json");
  assert.deepEqual(readKeyOrigins(file), {});

  assert.deepEqual(
    updateKeyOrigins(file, {
      "3717071": "SabbyCore (Sigma/Hubcap)",
      "3717072": "manual (owner)",
      bad: "ignored",
    }),
    {
      "3717071": "SabbyCore (Sigma/Hubcap)",
      "3717072": "manual (owner)",
    }
  );
  assert.deepEqual(readKeyOrigins(file), {
    "3717071": "SabbyCore (Sigma/Hubcap)",
    "3717072": "manual (owner)",
  });

  updateKeyOrigins(file, { "3717071": "manual (owner)" });
  assert.equal(readKeyOrigins(file)["3717071"], "manual (owner)");

  assert.equal(removeKeyOrigin(file, "3717072"), true);
  assert.equal(removeKeyOrigin(file, "3717072"), false);
  assert.deepEqual(readKeyOrigins(file), { "3717071": "manual (owner)" });
  assert.equal(sanitizeKeyOrigin("  line\nbreak  "), "line break");
  assert.equal(sanitizeKeyOrigin("", "local file"), "local file");
});

test("loadDepotKeys reports which layer supplied each depot key", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "dw-layers-"));
  const cacheFile = path.join(dir, "depotkeys.json");
  const keysFile = path.join(dir, "depotkeys.local.json");
  fs.writeFileSync(cacheFile, JSON.stringify({ "3717071": KEY_A }));
  fs.writeFileSync(keysFile, JSON.stringify({ "3717072": KEY_B }));

  const loaded = await loadDepotKeys({
    keysFile,
    cacheFile,
    keysUrl: "https://keys.invalid/depotkeys.json",
    env: { STEAM_DEPOT_KEYS: `3717073:${KEY_A},3717074:${KEY_B}` },
    fetchImpl: async () => {
      throw new Error("fresh cache should not be downloaded");
    },
  });

  assert.equal(loaded.keys["3717071"], KEY_A);
  assert.equal(loaded.layerOf("3717071"), "remote");
  assert.equal(loaded.layerOf("3717072"), "file");
  assert.equal(loaded.layerOf("3717073"), "env");
  assert.equal(loaded.layerOf("3717074"), "env");
  assert.equal(loaded.layerOf("9999999"), null);
  assert.equal(loaded.remoteSource, "cache");

  // Deleting a local override restores the lower remote layer.
  delete loaded.keys["3717072"];
  assert.equal(loaded.keys["3717072"], undefined);
  loaded.keys["3717071"] = KEY_B;
  assert.equal(loaded.layerOf("3717071"), "file");
  delete loaded.keys["3717071"];
  assert.equal(loaded.keys["3717071"], KEY_A);
  assert.equal(loaded.layerOf("3717071"), "remote");
});
