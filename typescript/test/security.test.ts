import { inspect } from "node:util";
import { describe, it, expect } from "vitest";
import { RaidClient, RaidApiError, type FetchLike } from "../src/index.js";
import { retryAfterMs } from "../src/client.js";

const BASE = "https://api.example.test";

function makeClient(fetch: FetchLike, overrides: Record<string, unknown> = {}): RaidClient {
  return new RaidClient({ apiKey: "secret-key-123", baseUrl: BASE, fetch, maxRetries: 0, ...overrides });
}

function counting(outcome: () => Response | never): { fetch: FetchLike; calls: RequestInit[] } {
  const calls: RequestInit[] = [];
  const fetch: FetchLike = async (_url, init) => {
    calls.push(init ?? {});
    return outcome();
  };
  return { fetch, calls };
}

function fetchFailed(code: string): Error {
  return Object.assign(new TypeError("fetch failed"), { cause: Object.assign(new Error(code), { code }) });
}

describe("POST is never retried once it may have been sent", () => {
  it.each([
    ["503", () => new Response("", { status: 503 })],
    ["timeout abort", () => { throw new DOMException("aborted", "AbortError"); }],
    ["connection reset", () => { throw fetchFailed("ECONNRESET"); }],
  ])("%s", async (_name, outcome) => {
    const { fetch, calls } = counting(outcome);
    await expect(makeClient(fetch, { maxRetries: 3 }).images.processFromUrl("https://x/y.jpg")).rejects.toBeInstanceOf(
      RaidApiError,
    );
    expect(calls).toHaveLength(1);
  });

  it.each([
    ["429", () => new Response("", { status: 429, headers: { "retry-after": "0" } })],
    ["connection refused", () => { throw fetchFailed("ECONNREFUSED"); }],
    ["DNS failure", () => { throw fetchFailed("ENOTFOUND"); }],
  ])("retries %s", async (_name, outcome) => {
    const { fetch, calls } = counting(outcome);
    await expect(makeClient(fetch, { maxRetries: 1 }).images.processFromUrl("https://x/y.jpg")).rejects.toBeInstanceOf(
      RaidApiError,
    );
    expect(calls).toHaveLength(2);
  });

  it("a GET still retries a timeout", async () => {
    const { fetch, calls } = counting(() => { throw new DOMException("aborted", "AbortError"); });
    await expect(makeClient(fetch, { maxRetries: 1 }).video.getJob("j")).rejects.toBeInstanceOf(RaidApiError);
    expect(calls).toHaveLength(2);
  });
});

describe("API key is not exposed", () => {
  it("is absent from inspect, keys and JSON", () => {
    const raid = makeClient(counting(() => new Response("")).fetch);
    expect(inspect(raid, { depth: 5, showHidden: true })).not.toContain("secret-key-123");
    expect(JSON.stringify(Object.entries(raid).map(([k]) => k))).not.toContain("apiKey");
    expect(String(raid)).not.toContain("secret-key-123");
  });

  it("is still sent on requests", async () => {
    const { fetch, calls } = counting(() => new Response("[]", { headers: { "content-type": "application/json" } }));
    await makeClient(fetch).video.listJobs();
    expect((calls[0]!.headers as Record<string, string>)["Authorization"]).toBe("Bearer secret-key-123");
  });
});

describe("redirects", () => {
  it("are refused so the key never follows one", async () => {
    const { fetch, calls } = counting(() => new Response("[]", { headers: { "content-type": "application/json" } }));
    await makeClient(fetch).video.listJobs();
    expect(calls[0]!.redirect).toBe("error");
  });
});

describe("path segments", () => {
  it("encodes a job id as one segment", async () => {
    const urls: string[] = [];
    const fetch: FetchLike = async (url) => {
      urls.push(url);
      return new Response("{}", { headers: { "content-type": "application/json" } });
    };
    await makeClient(fetch).video.getJob("../a?b#c");
    expect(urls[0]).toBe(`${BASE}/api/app/video-forensics/jobs/..%2Fa%3Fb%23c`);
  });

  it.each(["..", "."])("refuses a dot-segment id %s", async (id) => {
    const { fetch, calls } = counting(() => new Response("{}"));
    await expect(makeClient(fetch).factChecking.getJob(id)).rejects.toThrow(/invalid path segment/);
    expect(calls).toHaveLength(0);
  });
});

describe("Retry-After", () => {
  it.each([
    ["5", 5_000],
    ["99999", 60_000],
    ["Infinity", undefined],
    ["-3", undefined],
    ["Fri, 01 Jan 9999 00:00:00 GMT", 60_000],
    ["garbage", undefined],
  ])("%s → %s", (header, expected) => {
    expect(retryAfterMs(new Response("", { status: 429, headers: { "retry-after": header } }))).toBe(expected);
  });
});

describe("base URL", () => {
  const fetch = counting(() => new Response("")).fetch;
  it.each(["http://api.example.test", "ftp://api.example.test", "not a url"])("refuses %s", (baseUrl) => {
    expect(() => makeClient(fetch, { baseUrl })).toThrow(/baseUrl/);
  });
  it.each(["http://localhost:44300", "http://127.0.0.1:8080/", "http://[::1]:8080"])("allows %s", (baseUrl) => {
    expect(() => makeClient(fetch, { baseUrl })).not.toThrow();
  });
});
