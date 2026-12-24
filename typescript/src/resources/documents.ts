import type { RaidClient } from "../client.js";
import type {
  BatchCancelResult,
  BatchSubmitResponse,
  BatchSummaryPage,
  BinaryResponse,
  DocumentBatchItemPage,
  DocumentBatchProgress,
  DocumentBatchResultPage,
  DocumentAnalysis,
  DocumentAnalysisCreditInfo,
  DocumentType,
} from "../types.js";
import { TERMINAL_DOCUMENT_STATUSES } from "../types.js";
import { appendFile, type FileInput } from "../upload.js";
import { pollUntil, type PollOptions } from "../poll.js";
import { BatchRoutes, type BatchItemsOptions, type BatchListOptions } from "./batch.js";

/** Most analyses {@link Documents.status} reads in one call. */
export const MAX_STATUS_IDS = 50;

/** Options for {@link Documents.submitBatch}. */
export interface DocumentBatchSubmitOptions {
  /** Document type for the whole batch. Omit to let the pipeline classify each document. */
  docType?: DocumentType;
  /**
   * Per-file document types, one entry per file in file order, for a mixed batch. A blank
   * entry falls back to `docType`, then to automatic classification.
   */
  docTypes?: (DocumentType | "")[];
  /** Batch-wide: whether to extract and check data for the extractable document types. */
  extractData?: boolean;
  /** Caller-provided ID echoed back on the batch, to reconcile against your own systems. */
  externalId?: string;
}

export interface DocumentAnalyzeOptions {
  /**
   * Hint for the kind of document. Optional — the pipeline classifies the document itself
   * when this is omitted, and an unrecognized value is ignored rather than rejected.
   */
  docType?: DocumentType;
  /**
   * Whether to also extract and check the document's data when `docType` is one of the
   * extractable types (`commercial_registry`, `tax_card`, `utility_bill`). Defaults to on
   * server-side; pass `false` to skip extraction for this upload. Ignored for every other
   * type — extraction is decided from the submitted `docType`, never from the classifier.
   */
  extractData?: boolean;
}

export interface DocumentEvidenceOptions {
  /** Which feature lane's evidence to read. */
  feature: "tampering" | "consistency" | "anomaly";
  /** 1-based page number. */
  page?: number;
  /**
   * Read a recovered-redaction crop instead of the page raster — the `redaction-p{page}-….png`
   * name as it appears in the lane's `evidenceUris`.
   */
  redaction?: string;
}

/**
 * A full analysis runs for minutes, so the poll budget is far longer than the other
 * modalities' 5 minutes. Raise it with `timeoutMs` for long documents.
 */
const DEFAULT_ANALYZE_TIMEOUT_MS = 900_000;

/** True once an analysis will not change again. */
function isTerminal(analysis: DocumentAnalysis): boolean {
  return (TERMINAL_DOCUMENT_STATUSES as readonly string[]).includes(analysis.status);
}

/**
 * Document analysis — one upload returns both a document-level forensics verdict and
 * per-page tampering / AI-generation results.
 *
 * Asynchronous: `analyze` uploads and returns the record, then you poll `get` (or let
 * `analyzeAndWait` do it) until `status` is `completed` or `failed`.
 */
export class Documents {
  private readonly batches: BatchRoutes<DocumentBatchProgress, DocumentBatchResultPage, DocumentBatchItemPage>;

  constructor(private readonly client: RaidClient) {
    this.batches = new BatchRoutes(client, "/api/app/document-analysis");
  }

  /**
   * Upload a PDF or image for analysis. Requires the `document-image` scope.
   *
   * Returns the analysis record whether the server finished inside its wait budget or
   * not — the shape is identical either way, so check `status` (usually `processing`)
   * and poll {@link get} with `id`. Never re-upload to "retry" a still-running
   * analysis: the record is already there, and a second upload is a second charge.
   */
  analyze(file: FileInput, options: DocumentAnalyzeOptions = {}): Promise<DocumentAnalysis> {
    const form = new FormData();
    appendFile(form, "file", file);
    if (options.docType !== undefined) form.append("docType", options.docType);
    if (options.extractData !== undefined) form.append("extractData", String(options.extractData));

    return this.client.request<DocumentAnalysis>({
      method: "POST",
      path: "/api/app/document-analysis/analyze",
      form,
    });
  }

  /** Fetch one analysis. `pages` grows and `verdict` fills in as the analysis progresses. */
  get(id: string): Promise<DocumentAnalysis> {
    return this.client.request<DocumentAnalysis>({
      method: "GET",
      path: `/api/app/document-analysis/${encodeURIComponent(id)}`,
    });
  }

  /**
   * Fetch up to 50 analyses in one call — one request per polling tick when you track several
   * documents. Each entry has the shape {@link get} returns. Ids that are not found are left out
   * rather than failing the call, so compare the returned ids with the ones you asked for.
   */
  status(ids: string[]): Promise<DocumentAnalysis[]> {
    if (ids.length > MAX_STATUS_IDS) {
      throw new Error(`documents.status: at most ${MAX_STATUS_IDS} ids per call (got ${ids.length}).`);
    }
    return this.client.request<DocumentAnalysis[]>({
      method: "GET",
      path: "/api/app/document-analysis/status",
      query: { ids },
    });
  }

  /**
   * Download a finished analysis as a PDF case report (`application/pdf`): the verdict, risk
   * level, summary, which checks passed or flagged, the issues with their pages and suggested
   * next steps. Answers 404 while the analysis is still running, and for one that has no case
   * summary (a failed analysis, or one completed before case reports existed).
   */
  reportPdf(id: string): Promise<BinaryResponse> {
    return this.client.request<BinaryResponse>({
      method: "GET",
      path: `/api/app/document-analysis/${encodeURIComponent(id)}/report.pdf`,
      binary: true,
    });
  }

  /**
   * Upload a document and poll until the analysis is `completed` or `failed`.
   * Convenience over `analyze` + `get`; the poll budget defaults to 15 minutes.
   *
   * Terminal means the verdict is final. Data extraction (the three extractable
   * `docType`s) finishes after the verdict, so `dataStatus` may still be `pending` on the
   * returned record — keep polling {@link get} if you need the extracted data.
   */
  async analyzeAndWait(
    file: FileInput,
    options: DocumentAnalyzeOptions & PollOptions = {},
  ): Promise<DocumentAnalysis> {
    const { intervalMs, timeoutMs, onPoll, ...analyzeOptions } = options;
    const submitted = await this.analyze(file, analyzeOptions);
    // The upload may already have come back terminal — don't spend a poll to learn that.
    if (isTerminal(submitted)) {
      onPoll?.(submitted);
      return submitted;
    }
    return pollUntil<DocumentAnalysis>(
      () => this.get(submitted.id),
      isTerminal,
      (analysis) => analysis.status,
      {
        intervalMs,
        timeoutMs: timeoutMs ?? DEFAULT_ANALYZE_TIMEOUT_MS,
        onPoll: onPoll as PollOptions["onPoll"],
      },
    );
  }

  /**
   * Fetch the rendered raster for one page (`image/png`) — the exact pixels a page's
   * `editedRegions` coordinates are measured against, so region boxes can be drawn on it
   * directly. Available while the page's `hasImage` is true.
   */
  pageImage(id: string, pageNumber: number): Promise<BinaryResponse> {
    return this.client.request<BinaryResponse>({
      method: "GET",
      path: `/api/app/document-analysis/${encodeURIComponent(id)}/pages/${pageNumber}/image`,
      binary: true,
    });
  }

  /**
   * Fetch one forensics evidence raster for a feature lane and page. The storage URI is
   * resolved server-side from this analysis's own verdict — you address a crop by lane and
   * page, never by URI.
   */
  evidence(id: string, options: DocumentEvidenceOptions): Promise<BinaryResponse> {
    return this.client.request<BinaryResponse>({
      method: "GET",
      path: `/api/app/document-analysis/${encodeURIComponent(id)}/evidence`,
      query: { feature: options.feature, page: options.page, redaction: options.redaction },
      binary: true,
    });
  }

  /**
   * Queue documents for the full analysis in a later scheduled window, at the batch rate.
   * Requires the `document-image` scope and batch mode enabled for the account.
   *
   * Returns immediately with a batch ID — **no verdicts**. Every file is validated first, then
   * credits are deducted on acceptance; a document that produces no usable output is refunded.
   * One request must stay under 31 MB, so split a large set into several batches.
   */
  async submitBatch(files: FileInput[], options: DocumentBatchSubmitOptions = {}): Promise<BatchSubmitResponse> {
    if (files.length === 0) {
      throw new Error("submitBatch requires at least one document");
    }
    const form = new FormData();
    for (const file of files) {
      appendFile(form, "files", file);
    }
    if (options.docType !== undefined) form.append("docType", options.docType);
    for (const docType of options.docTypes ?? []) form.append("docTypes", docType);
    if (options.extractData !== undefined) form.append("extractData", String(options.extractData));
    if (options.externalId) form.append("externalId", options.externalId);

    return this.client.request<BatchSubmitResponse>({
      method: "POST",
      path: "/api/app/document-analysis/batches",
      form,
    });
  }

  /** Current status and counters for one batch. */
  getBatch(batchId: string): Promise<DocumentBatchProgress> {
    return this.batches.get(batchId);
  }

  /** Your document batches, newest first. */
  listBatches(options: BatchListOptions = {}): Promise<BatchSummaryPage> {
    return this.batches.list(options);
  }

  /**
   * The queue state of every document in a batch, in upload order. Once a document is handed to
   * the pipeline its `jobId` is the analysis to fetch with {@link get}. No verdicts — those are
   * on {@link batchResults}.
   */
  batchItems(batchId: string, options: BatchItemsOptions = {}): Promise<DocumentBatchItemPage> {
    return this.batches.items(batchId, options);
  }

  /**
   * The headline per document in upload order — `fusedVerdict`, probability, page counts — plus
   * the `jobId` of the full analysis. Fetch {@link get} with that `jobId` for the per-page detail.
   */
  batchResults(batchId: string, options: BatchListOptions = {}): Promise<DocumentBatchResultPage> {
    return this.batches.results(batchId, options);
  }

  /** Cancel the documents still waiting and refund their credits. Documents already running finish. */
  cancelBatch(batchId: string): Promise<BatchCancelResult> {
    return this.batches.cancel(batchId);
  }

  /**
   * Queue a batch and poll until it is terminal. **Rarely what you want**: a batch can take
   * hours, so prefer {@link Documents.submitBatch}, persist the ID, and collect results later.
   */
  async submitBatchAndWait(
    files: FileInput[],
    options: DocumentBatchSubmitOptions & PollOptions = {},
  ): Promise<DocumentBatchProgress> {
    const { intervalMs, timeoutMs, onPoll, ...submitOptions } = options;
    const { batchId } = await this.submitBatch(files, submitOptions);
    return this.batches.wait(batchId, { intervalMs, timeoutMs, onPoll });
  }

  /**
   * Read the live credit balance and upload constraints (size ceilings, batch limits,
   * request concurrency). Call it before a batch instead of hard-coding the defaults —
   * they are server-side settings and can change without an SDK release.
   */
  creditInfo(): Promise<DocumentAnalysisCreditInfo> {
    return this.client.request<DocumentAnalysisCreditInfo>({
      method: "GET",
      path: "/api/app/document-analysis/credit-info",
    });
  }
}
