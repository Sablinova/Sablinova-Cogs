import test from "node:test";
import assert from "node:assert/strict";
import { ManifestProvider } from "../src/steam/provider.js";

const ok = (text = "12735369011024402086") => ({ ok: true, status: 200, text: async () => text });
const status = (code, headers = {}) => ({
  ok: false,
  status: code,
  headers: new Headers(headers),
  text: async () => "error",
});

const noSleep = { sleepImpl: async () => {} };

test("retries a transient 503 and returns the next valid code", async () => {
  const calls = [];
  const fetchImpl = async (url) => {
    calls.push(url);
    return calls.length === 1 ? status(503) : ok("99887766");
  };
  const p = new ManifestProvider("https://provider.test", { fetchImpl, ...noSleep });
  const code = await p.getRequestCode("5243514340215829514");
  assert.equal(code, "99887766");
  assert.equal(calls.length, 2);
  assert.equal(calls[0], "https://provider.test/manifest/5243514340215829514");
});

test("retries network errors and timeouts", async () => {
  let calls = 0;
  const fetchImpl = async () => {
    calls += 1;
    if (calls < 3) throw new Error("socket hang up");
    return ok("555");
  };
  const p = new ManifestProvider("https://provider.test", { fetchImpl, ...noSleep });
  assert.equal(await p.getRequestCode("42"), "555");
  assert.equal(calls, 3);
});

test("does not retry hard client errors like 404", async () => {
  let calls = 0;
  const fetchImpl = async () => {
    calls += 1;
    return status(404);
  };
  const p = new ManifestProvider("https://provider.test", { fetchImpl, ...noSleep });
  await assert.rejects(() => p.getRequestCode("42"), /responded 404/);
  assert.equal(calls, 1);
});

test("gives up after the configured attempts with the last error", async () => {
  let calls = 0;
  const fetchImpl = async () => {
    calls += 1;
    return status(503);
  };
  const p = new ManifestProvider("https://provider.test", { fetchImpl, attempts: 3, ...noSleep });
  await assert.rejects(() => p.getRequestCode("42"), /responded 503/);
  assert.equal(calls, 3);
});

test("backs off exponentially and honors Retry-After", async () => {
  const delays = [];
  let calls = 0;
  const fetchImpl = async () => {
    calls += 1;
    if (calls === 1) return status(503);
    if (calls === 2) return status(429, { "retry-after": "2" });
    if (calls === 3) return { ok: true, status: 200, text: async () => "<html>bad gateway</html>" };
    return ok("123");
  };
  const p = new ManifestProvider("https://provider.test", {
    fetchImpl,
    attempts: 5,
    retryBaseMs: 100,
    retryMaxMs: 5000,
    sleepImpl: async (ms) => { delays.push(ms); },
  });
  assert.equal(await p.getRequestCode("42"), "123");
  assert.deepEqual(delays, [100, 2000, 400]);
});

test("rejects invalid manifest ids without calling the provider", async () => {
  let calls = 0;
  const p = new ManifestProvider("https://provider.test", {
    fetchImpl: async () => { calls += 1; return ok(); },
    ...noSleep,
  });
  await assert.rejects(() => p.getRequestCode("abc"), /Invalid manifest id/);
  assert.equal(calls, 0);
});

test("disabled provider fails fast", async () => {
  const p = new ManifestProvider("");
  assert.equal(p.enabled, false);
  await assert.rejects(() => p.getRequestCode("42"), /No manifest provider configured/);
});
