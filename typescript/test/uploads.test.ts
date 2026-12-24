import { describe, it, expect } from "vitest";
import { RaidClient, RaidApiError, MAX_REQUEST_BYTES, type FetchLike } from "../src/index.js";

const BASE = "https://api.example.test";
const STORAGE = "https://storage.example.test/session/abc";
const UPLOAD_ID = "5b0d7c1e-2f3a-4b5c-8d9e-0a1b2c3d4e5f";

interface Call {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: unknown;
}

type Handler = (call: Call) => Response;

/** A fetch that records each call and answers from `handler`. */
function router(handler: Handler): { fetch: FetchLike; calls: Call[] } {
  const calls: Call[] = [];
  const fetch: FetchLike = async (url, init) => {
    const call: Call = {
      method: init?.method ?? "GET",
      url,
      headers: { ...(init?.headers as Record<string, string>) },
      body: init?.body,
    };
    calls.push(call);
    return handler(call);
  };
  return { fetch, calls };
}

const last = (calls: Call[]): Call => calls[calls.length - 1]!;

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

const session = (url = STORAGE) => json(200, { uploadId: UPLOAD_ID, uploadUrl: url, expiresAt: "2026-12-17T10:00:00Z" });

/** The happy path for every direct-upload route; override one with `overrides`. */
function api(overrides: Partial<Record<string, Handler>> = {}): Handler {
  return (call) => {
    const route = call.url.startsWith(STORAGE) ? "PUT storage" : `${call.method} ${new URL(call.url).pathname}`;
    const custom = overrides[route];
    if (custom) return custom(call);
    if (route === "PUT storage") return new Response("", { status: 200 });
    if (route.endsWith("/uploads")) return session();
    if (route.startsWith("DELETE")) return new Response(null, { status: 204 });
    return json(200, { images: [], ok: true });
  };
}

function client(fetch: FetchLike, overrides: Record<string, unknown> = {}): RaidClient {
  return new RaidClient({ apiKey: "secret-key-123", baseUrl: BASE, fetch, maxRetries: 0, ...overrides });
}

const big = () => ({ data: new Uint8Array(MAX_REQUEST_BYTES + 1), fileName: "scan.tiff" });

describe("direct upload, images", () => {
  it("sends a file too large for one request straight to storage, then analyzes it", async () => {
    const { fetch, calls } = router(api());
    await client(fetch).images.process(big(), { externalId: "ext-1" });

    expect(calls.map((c) => `${c.method} ${c.url}`)).toEqual([
      `POST ${BASE}/api/app/image-forensics/uploads`,
      `PUT ${STORAGE}`,
      `POST ${BASE}/api/app/image-forensics/process-uploaded`,
    ]);
    expect(JSON.parse(calls[0]!.body as string)).toEqual({ fileName: "scan.tiff", sizeBytes: MAX_REQUEST_BYTES + 1 });
    expect(JSON.parse(calls[2]!.body as string)).toEqual({ uploadIds: [UPLOAD_ID], externalId: "ext-1" });
  });

  it("never sends the API key to the storage URL, whichever header carries it", async () => {
    for (const authHeader of ["bearer", "x-api-key"] as const) {
      const { fetch, calls } = router(api());
      await client(fetch, { authHeader }).images.process(big());
      const put = calls.find((c) => c.method === "PUT")!;
      expect(put.headers).toEqual({});
      expect(JSON.stringify(put.headers)).not.toContain("secret-key-123");
    }
  });

  it("keeps small files on the single request", async () => {
    const { fetch, calls } = router(api());
    await client(fetch).images.process({ data: new Uint8Array(10), fileName: "a.jpg" });
    expect(calls.map((c) => c.url)).toEqual([`${BASE}/api/app/image-forensics/process`]);
  });

  it("uploads several images and analyzes them in one call, in order", async () => {
    let n = 0;
    const { fetch, calls } = router(
      api({ "POST /api/app/image-forensics/uploads": () => json(200, { uploadId: `id-${++n}`, uploadUrl: STORAGE, expiresAt: "x" }) }),
    );
    const half = { data: new Uint8Array(MAX_REQUEST_BYTES / 2), fileName: "a.png" };
    await client(fetch).images.process([half, { ...half, fileName: "b.png" }]);
    expect(JSON.parse(last(calls).body as string)).toEqual({ uploadIds: ["id-1", "id-2"] });
  });
});

describe("direct upload, audio", () => {
  it("passes the workflow to process-uploaded", async () => {
    const { fetch, calls } = router(api());
    await client(fetch).audio.process(big(), { workflowType: 4, sourceUrl: "https://x/y" });
    const final = last(calls);
    expect(final.url).toBe(`${BASE}/api/app/voice-analysis/process-uploaded`);
    expect(JSON.parse(final.body as string)).toEqual({ uploadId: UPLOAD_ID, workflowType: 4, sourceUrl: "https://x/y" });
  });
});

describe("direct upload failures", () => {
  it("explains UPLOAD:UNAVAILABLE as a file too large for the account", async () => {
    const { fetch } = router(
      api({
        "POST /api/app/voice-analysis/uploads": () =>
          json(400, { error: { code: "UPLOAD:UNAVAILABLE", message: "Large files can't be uploaded" } }),
      }),
    );
    const err = await client(fetch).audio.process(big()).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(RaidApiError);
    expect((err as RaidApiError).code).toBe("UPLOAD:UNAVAILABLE");
    expect((err as RaidApiError).message).toMatch(/too large to send in one request/);
  });

  it("never resends process-uploaded and discards the upload when it fails", async () => {
    const { fetch, calls } = router(api({ "POST /api/app/image-forensics/process-uploaded": () => json(503, {}) }));
    await expect(client(fetch, { maxRetries: 3 }).images.process(big())).rejects.toBeInstanceOf(RaidApiError);
    expect(calls.filter((c) => c.url.endsWith("/process-uploaded"))).toHaveLength(1);
    expect(last(calls).method).toBe("DELETE");
    expect(last(calls).url).toBe(`${BASE}/api/app/image-forensics/uploads/${UPLOAD_ID}`);
  });

  it("resumes from what storage kept after a dropped send", async () => {
    let puts = 0;
    const { fetch, calls } = router(
      api({
        "PUT storage": (call) => {
          puts++;
          if (puts === 1) return new Response("", { status: 503 });
          if (call.headers["Content-Range"] === `bytes */${MAX_REQUEST_BYTES + 1}`) {
            return new Response("", { status: 308, headers: { range: "bytes=0-99" } });
          }
          return new Response("", { status: 200 });
        },
      }),
    );
    await client(fetch).images.process(big());
    const resumed = calls.filter((c) => c.method === "PUT")[2]!;
    expect(resumed.headers["Content-Range"]).toBe(`bytes 100-${MAX_REQUEST_BYTES}/${MAX_REQUEST_BYTES + 1}`);
    expect((resumed.body as Blob).size).toBe(MAX_REQUEST_BYTES + 1 - 100);
    expect(last(calls).url).toMatch(/process-uploaded$/);
  });

  it("refuses a non-https upload URL and keeps it out of the error", async () => {
    const plain = "http://storage.example.test/session/secret-token";
    const { fetch, calls } = router(api({ "POST /api/app/image-forensics/uploads": () => session(plain) }));
    const err = await client(fetch).images.process(big()).catch((e: unknown) => e);
    expect(String(err)).not.toContain("secret-token");
    expect(calls.some((c) => c.url === plain)).toBe(false);
    expect(last(calls).method).toBe("DELETE");
  });

  it("fails fast on a storage 4xx without leaking the URL", async () => {
    const { fetch } = router(api({ "PUT storage": () => new Response("", { status: 403 }) }));
    const err = await client(fetch).images.process(big()).catch((e: unknown) => e);
    expect((err as RaidApiError).status).toBe(403);
    expect(String(err)).not.toContain(STORAGE);
  });
});

describe("batch items, document status and case report", () => {
  it.each([
    ["images", "/api/app/image-forensics"],
    ["audio", "/api/app/voice-analysis"],
    ["documents", "/api/app/document-analysis"],
  ] as const)("%s.batchItems reads the items route with its filter", async (resource, base) => {
    const { fetch, calls } = router(() => json(200, { items: [], totalCount: 0 }));
    await client(fetch)[resource].batchItems("a/b", { status: "Failed", take: 10 });
    expect(calls[0]!.url).toBe(`${BASE}${base}/batches/a%2Fb/items?take=10&status=Failed`);
  });

  it("documents.status repeats ids and refuses more than 50", async () => {
    const { fetch, calls } = router(() => json(200, []));
    const raid = client(fetch);
    await raid.documents.status(["a", "b"]);
    expect(calls[0]!.url).toBe(`${BASE}/api/app/document-analysis/status?ids=a&ids=b`);
    expect(() => raid.documents.status(Array.from({ length: 51 }, (_, i) => `${i}`))).toThrow(/at most 50/);
  });

  it("documents.reportPdf returns the PDF bytes", async () => {
    const { fetch, calls } = router(
      () => new Response(new Uint8Array([37, 80, 68, 70]), { status: 200, headers: { "content-type": "application/pdf" } }),
    );
    const pdf = await client(fetch).documents.reportPdf("x y");
    expect(calls[0]!.url).toBe(`${BASE}/api/app/document-analysis/x%20y/report.pdf`);
    expect(pdf.contentType).toBe("application/pdf");
    expect(Array.from(pdf.data)).toEqual([37, 80, 68, 70]);
  });
});
