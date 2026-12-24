import type { RaidClient } from "../client.js";
import type { BatchCancelResult, BatchSummaryPage } from "../types.js";
import { pollUntil, type PollOptions } from "../poll.js";

/** Paging options for `listBatches` and `batchResults`. */
export interface BatchListOptions {
  skip?: number;
  take?: number;
}

/** Paging and filter options for `batchItems`. */
export interface BatchItemsOptions extends BatchListOptions {
  /** Only items in this state, for example `"Failed"`. */
  status?: string;
}

/**
 * The status / list / items / results / cancel / wait routes every batch tier shares under
 * `<basePath>/batches`. The submit request differs per modality, so each resource builds it.
 */
export class BatchRoutes<TProgress extends { isTerminal?: boolean; status?: string }, TResultPage, TItemPage> {
  constructor(
    private readonly client: RaidClient,
    private readonly basePath: string,
  ) {}

  private path(batchId: string, suffix = ""): string {
    return `${this.basePath}/batches/${encodeURIComponent(batchId)}${suffix}`;
  }

  get(batchId: string): Promise<TProgress> {
    return this.client.request<TProgress>({ method: "GET", path: this.path(batchId) });
  }

  list(options: BatchListOptions = {}): Promise<BatchSummaryPage> {
    return this.client.request<BatchSummaryPage>({
      method: "GET",
      path: `${this.basePath}/batches`,
      query: { skip: options.skip, take: options.take },
    });
  }

  results(batchId: string, options: BatchListOptions = {}): Promise<TResultPage> {
    return this.client.request<TResultPage>({
      method: "GET",
      path: this.path(batchId, "/results"),
      query: { skip: options.skip, take: options.take },
    });
  }

  items(batchId: string, options: BatchItemsOptions = {}): Promise<TItemPage> {
    return this.client.request<TItemPage>({
      method: "GET",
      path: this.path(batchId, "/items"),
      query: { skip: options.skip, take: options.take, status: options.status },
    });
  }

  cancel(batchId: string): Promise<BatchCancelResult> {
    return this.client.request<BatchCancelResult>({ method: "POST", path: this.path(batchId, "/cancel"), json: {} });
  }

  /** Poll on the server-computed `isTerminal`, never a status allow-list. */
  async wait(batchId: string | undefined, options: PollOptions = {}): Promise<TProgress> {
    if (!batchId) throw new Error("submitBatch did not return a batchId");
    return pollUntil(
      () => this.get(batchId),
      (batch) => batch.isTerminal === true,
      (batch) => batch.status ?? "unknown",
      options,
    );
  }
}
