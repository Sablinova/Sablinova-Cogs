// Manifest request-code provider.
//
// Given a Steam depot manifest GID, the provider returns a short-lived
// "manifest request code" that Steam's content servers accept when fetching
// that manifest anonymously:
//
//   GET {baseUrl}/manifest/{manifestId}  ->  <request code as decimal text>
//
// The request code expires, so it must be fetched immediately before use.
// The public provider occasionally answers 503/502/504 under load, so
// transient failures are retried with exponential backoff before giving up.
const RETRYABLE_STATUS = new Set([408, 425, 429, 500, 502, 503, 504]);
const DEFAULT_ATTEMPTS = 4;
const DEFAULT_TIMEOUT_MS = 15_000;
const DEFAULT_RETRY_BASE_MS = 400;
const DEFAULT_RETRY_MAX_MS = 5_000;

const defaultSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export class ManifestProvider {
  constructor(
    baseUrl,
    {
      timeoutMs = DEFAULT_TIMEOUT_MS,
      fetchImpl = fetch,
      attempts = DEFAULT_ATTEMPTS,
      retryBaseMs = DEFAULT_RETRY_BASE_MS,
      retryMaxMs = DEFAULT_RETRY_MAX_MS,
      sleepImpl = defaultSleep,
    } = {}
  ) {
    this.baseUrl = (baseUrl ?? "").replace(/\/+$/, "");
    this.timeoutMs = timeoutMs;
    this.fetch = fetchImpl;
    this.attempts = Math.max(1, attempts);
    this.retryBaseMs = retryBaseMs;
    this.retryMaxMs = retryMaxMs;
    this.sleep = sleepImpl;
  }

  get enabled() {
    return this.baseUrl.length > 0;
  }

  /** Delay before the next attempt, honoring a numeric Retry-After header. */
  _retryDelay(attempt, res) {
    const retryAfter = res?.headers?.get?.("retry-after");
    if (retryAfter && /^\d+$/.test(retryAfter.trim())) {
      return Math.min(this.retryMaxMs, Number(retryAfter.trim()) * 1000);
    }
    return Math.min(this.retryMaxMs, this.retryBaseMs * 2 ** attempt);
  }

  /**
   * @param {string|bigint} manifestId Steam depot manifest GID
   * @returns {Promise<string>} manifest request code
   */
  async getRequestCode(manifestId) {
    if (!this.enabled) throw new Error("No manifest provider configured (set MANIFEST_PROVIDER_URL)");
    const id = String(manifestId);
    if (!/^\d{1,20}$/.test(id)) throw new Error(`Invalid manifest id: ${id}`);

    let lastError;
    for (let attempt = 0; attempt < this.attempts; attempt++) {
      let res;
      try {
        res = await this.fetch(`${this.baseUrl}/manifest/${id}`, {
          signal: AbortSignal.timeout(this.timeoutMs),
        });
      } catch (error) {
        // Network error or timeout: transient, retry.
        lastError = new Error(`Manifest provider request failed for ${id}: ${error.message}`);
        if (attempt < this.attempts - 1) {
          await this.sleep(this._retryDelay(attempt));
          continue;
        }
        break;
      }

      if (!res.ok) {
        lastError = new Error(`Manifest provider responded ${res.status} for ${id}`);
        const retryable = RETRYABLE_STATUS.has(res.status);
        // Drain the body so the connection can be reused.
        try {
          await res.text();
        } catch {
          // ignore body read errors
        }
        if (!retryable) throw lastError;
        if (attempt < this.attempts - 1) {
          await this.sleep(this._retryDelay(attempt, res));
          continue;
        }
        break;
      }

      const text = (await res.text()).trim();
      if (/^\d{1,20}$/.test(text)) return text;
      // A 200 with an unexpected body is usually a transient gateway page.
      lastError = new Error(`Manifest provider returned an unexpected value for ${id}`);
      if (attempt < this.attempts - 1) {
        await this.sleep(this._retryDelay(attempt, res));
        continue;
      }
      break;
    }
    throw lastError;
  }
}
