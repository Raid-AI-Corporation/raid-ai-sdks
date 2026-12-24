import type { RaidClient } from "../client.js";
import { RaidApiError } from "../errors.js";
import type { DirectUploadSession } from "../types.js";
import { fileSize, MAX_REQUEST_BYTES, type FileInput } from "../upload.js";

/** Storage attempts for one file: the first send plus resumes after a dropped connection. */
const STORAGE_ATTEMPTS = 8;

/**
 * The direct upload steps one modality shares under `<basePath>/uploads`: open a session, send the
 * bytes straight to storage, and discard an upload that will not be analyzed. The analyze step
 * (`process-uploaded`) differs per modality, so each resource builds it.
 */
export class DirectUploads {
  constructor(
    private readonly client: RaidClient,
    private readonly basePath: string,
  ) {}

  /** Open a session and send the file's bytes. Resolves to the `uploadId`. */
  async upload(file: FileInput): Promise<string> {
    const size = fileSize(file);
    const session = await this.start(file.fileName, size);
    try {
      await this.send(session.uploadUrl, file.data, size);
    } catch (err) {
      await this.discard(session.uploadId).catch(() => undefined);
      throw err;
    }
    return session.uploadId;
  }

  /** Delete an upload that will not be analyzed. Always succeeds for an unknown or used id. */
  discard(uploadId: string): Promise<void> {
    return this.client.request<void>({
      method: "DELETE",
      path: `${this.basePath}/uploads/${encodeURIComponent(uploadId)}`,
    });
  }

  /**
   * Upload every file, then run `analyze` on their ids. Any upload left over when a step fails is
   * discarded, best effort. `analyze` is a POST and is never resent: it is where credits move.
   */
  async run<T>(files: FileInput[], analyze: (uploadIds: string[]) => Promise<T>): Promise<T> {
    const ids: string[] = [];
    try {
      for (const file of files) ids.push(await this.upload(file));
      return await analyze(ids);
    } catch (err) {
      await Promise.all(ids.map((id) => this.discard(id).catch(() => undefined)));
      throw err;
    }
  }

  private async start(fileName: string, sizeBytes: number): Promise<DirectUploadSession> {
    try {
      return await this.client.request<DirectUploadSession>({
        method: "POST",
        path: `${this.basePath}/uploads`,
        json: { fileName, sizeBytes },
      });
    } catch (err) {
      if (err instanceof RaidApiError && err.code === "UPLOAD:UNAVAILABLE") {
        throw new RaidApiError(
          err.status,
          `${fileName} is too large to send in one request (${MAX_REQUEST_BYTES.toLocaleString("en-US")} bytes), ` +
            "and direct uploads are not available on this account. Send a smaller file.",
          { code: err.code, body: err.body, requestId: err.requestId },
        );
      }
      throw err;
    }
  }

  /**
   * PUT the bytes to the storage session. After a dropped connection or a 5xx / 429 it asks the
   * session how much it kept (an empty PUT, answered `308` with a `Range` header) and sends the
   * rest. Safe to repeat: storage keeps exactly the bytes it acknowledged.
   */
  private async send(url: string, data: FileInput["data"], size: number): Promise<void> {
    const blob = data instanceof Blob ? data : new Blob([data as BlobPart]);
    let offset = 0;
    let failure: RaidApiError | undefined;
    for (let attempt = 1; attempt <= STORAGE_ATTEMPTS; attempt++) {
      try {
        if (attempt > 1) {
          await sleep(500 * 2 ** Math.min(attempt - 2, 5));
          const status = await this.client.putToStorage(url, new Uint8Array(0), { "Content-Range": `bytes */${size}` });
          if (status.ok) return;
          if (status.status === 308) offset = resumeOffset(status.headers.get("range"));
          else if (!isTransient(status.status)) throw storageError(status.status);
          else {
            failure = storageError(status.status);
            continue;
          }
        }
        const headers: Record<string, string> =
          offset > 0 ? { "Content-Range": `bytes ${offset}-${size - 1}/${size}` } : {};
        const res = await this.client.putToStorage(url, offset > 0 ? blob.slice(offset) : blob, headers);
        if (res.ok) return;
        if (!isTransient(res.status)) throw storageError(res.status);
        failure = storageError(res.status);
      } catch (err) {
        if (!(err instanceof RaidApiError) || err.status !== 0) throw err;
        failure = err;
      }
    }
    throw failure ?? storageError(0);
  }
}

function isTransient(status: number): boolean {
  return status === 429 || status >= 500;
}

/** Next byte to send, from a `308`'s `Range: bytes=0-N` (no header: nothing was kept). */
function resumeOffset(range: string | null): number {
  const match = range?.match(/bytes=0-(\d+)/);
  return match ? Number(match[1]) + 1 : 0;
}

function storageError(status: number): RaidApiError {
  return new RaidApiError(status, `Upload to storage failed with HTTP ${status}`);
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
