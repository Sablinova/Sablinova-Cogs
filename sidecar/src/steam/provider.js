// Manifest request-code provider.
//
// Given a Steam depot manifest GID, the provider returns a short-lived
// "manifest request code" that Steam's content servers accept when fetching
// that manifest anonymously:
//
//   GET {baseUrl}/manifest/{manifestId}  ->  <request code as decimal text>
//
// The request code expires, so it must be fetched immediately before use.
export class ManifestProvider {
  constructor(baseUrl, { timeoutMs = 15_000, fetchImpl = fetch } = {}) {
    this.baseUrl = (baseUrl ?? "").replace(/\/+$/, "");
    this.timeoutMs = timeoutMs;
    this.fetch = fetchImpl;
  }

  get enabled() {
    return this.baseUrl.length > 0;
  }

  /**
   * @param {string|bigint} manifestId Steam depot manifest GID
   * @returns {Promise<string>} manifest request code
   */
  async getRequestCode(manifestId) {
    if (!this.enabled) throw new Error("No manifest provider configured (set MANIFEST_PROVIDER_URL)");
    const id = String(manifestId);
    if (!/^\d{1,20}$/.test(id)) throw new Error(`Invalid manifest id: ${id}`);
    const res = await this.fetch(`${this.baseUrl}/manifest/${id}`, {
      signal: AbortSignal.timeout(this.timeoutMs),
    });
    if (!res.ok) throw new Error(`Manifest provider responded ${res.status} for ${id}`);
    const text = (await res.text()).trim();
    if (!/^\d{1,20}$/.test(text)) throw new Error(`Manifest provider returned an unexpected value for ${id}`);
    return text;
  }
}
