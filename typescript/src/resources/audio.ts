import type { RaidClient } from "../client.js";
import type {
  AudioBatchItemPage,
  AudioBatchProgress,
  AudioBatchResultPage,
  AudioBatchSubmitResponse,
  BatchCancelResult,
  BatchSummaryPage,
  VoiceAnalysisCreditInfo,
  VoiceAnalysisResponse,
  VoiceWorkflowType,
} from "../types.js";
import { appendFile, needsDirectUpload, type FileInput } from "../upload.js";
import type { PollOptions } from "../poll.js";
import { BatchRoutes, type BatchItemsOptions, type BatchListOptions } from "./batch.js";
import { DirectUploads } from "./directUpload.js";

/** Voice workflow selector — mirrors `VoiceWorkflowType` in the API. */
export const VoiceWorkflow = {
  TranscriptionOnly: 1,
  IntelligenceOnly: 2,
  Combined: 3,
  /** Default — detect whether a voice is AI-generated or cloned. */
  AiDetectionOnly: 4,
} as const satisfies Record<string, VoiceWorkflowType>;

export interface AudioProcessOptions {
  /** Which workflow to run (default `4` — AI-voice detection). */
  workflowType?: VoiceWorkflowType;
  /** Text to analyze for the Intelligence / Combined workflows (max 50,000 chars). */
  textInput?: string;
  /** Context to guide analysis (max 500 chars). */
  contextHints?: string;
  /** Source URL of the audio, recorded for your own auditing. */
  sourceUrl?: string;
}

/** Options for {@link Audio.submitBatch}. */
export interface AudioBatchSubmitOptions {
  /** Caller-provided ID echoed back on the batch, to reconcile against your own systems. */
  externalId?: string;
}

export interface AudioProcessFromUrlOptions {
  workflowType?: VoiceWorkflowType;
  textInput?: string;
  contextHints?: string;
}

/**
 * Voice analysis — detect AI-generated / cloned voices, with optional transcription + intelligence.
 * Synchronous.
 *
 * `detectionConfidence` on the response is confidence in the verdict that was reported, measured
 * as distance past the decision boundary — NOT the probability that the audio is AI-generated.
 * `0.5` means the clip landed on the boundary itself, and the opposite verdict's confidence is not
 * `1 - detectionConfidence`.
 *
 * `metadata` is typed as `VoiceDetectionDetails` for the detection workflow. Which detector runs
 * is chosen per account by the Raid AI platform — there is no selector on the request — and every
 * field in it is optional. The number to show a user is `metadata.score` (a percentile against the
 * detector's own genuine speech, valid when `score_basis` says so); `metadata.p_fake` is a raw
 * ranking, not a probability, and must not be shown as a percentage. `metadata.provider` names the
 * detector that produced the verdict, as an open string.
 */
export class Audio {
  private readonly batches: BatchRoutes<AudioBatchProgress, AudioBatchResultPage, AudioBatchItemPage>;
  private readonly uploads: DirectUploads;

  constructor(private readonly client: RaidClient) {
    this.batches = new BatchRoutes(client, "/api/app/voice-analysis");
    this.uploads = new DirectUploads(client, "/api/app/voice-analysis");
  }

  /**
   * Analyze an audio file. Requires an API key with the `audio` scope. AI voice detection is
   * charged per started minute of audio, measured from the file.
   *
   * The file must fit the account's `maxFileSizeMB` (see {@link creditInfo}). A file larger than
   * one request can carry (`MAX_REQUEST_BYTES`) is sent straight to storage with the direct
   * upload flow and then analyzed; the result and the credits are the same either way. Raise the
   * client `timeoutMs` for very large files.
   */
  process(file: FileInput, options: AudioProcessOptions = {}): Promise<VoiceAnalysisResponse> {
    if (needsDirectUpload([file])) {
      return this.uploads.run([file], ([id]) => this.processUploaded(id!, options));
    }
    const form = new FormData();
    appendFile(form, "audioFile", file);
    if (options.workflowType !== undefined) form.append("input.WorkflowType", String(options.workflowType));
    if (options.textInput !== undefined) form.append("input.TextInput", options.textInput);
    if (options.contextHints !== undefined) form.append("input.ContextHints", options.contextHints);
    if (options.sourceUrl !== undefined) form.append("sourceUrl", options.sourceUrl);

    return this.client.request<VoiceAnalysisResponse>({
      method: "POST",
      path: "/api/app/voice-analysis/process",
      form,
    });
  }

  /**
   * Direct upload, step 1 and 2: open an upload session for one file and send its bytes straight
   * to storage. Resolves to the `uploadId` to pass to {@link processUploaded}. The storage URL is
   * never sent the API key. {@link process} does this for you when a file is too large; call it
   * yourself only to upload ahead of time.
   */
  upload(file: FileInput): Promise<string> {
    return this.uploads.upload(file);
  }

  /**
   * Direct upload, step 3: analyze a finished upload. Same checks, credits and response as
   * {@link process}. Each upload is analyzed once; a refused call charges nothing and leaves the
   * upload usable until it expires.
   */
  processUploaded(uploadId: string, options: AudioProcessOptions = {}): Promise<VoiceAnalysisResponse> {
    return this.client.request<VoiceAnalysisResponse>({
      method: "POST",
      path: "/api/app/voice-analysis/process-uploaded",
      json: {
        uploadId,
        workflowType: options.workflowType,
        textInput: options.textInput,
        contextHints: options.contextHints,
        sourceUrl: options.sourceUrl,
      },
    });
  }

  /** Discard an upload you will not analyze. Unused uploads are also removed within a day. */
  discardUpload(uploadId: string): Promise<void> {
    return this.uploads.discard(uploadId);
  }

  /** Analyze audio fetched from a public URL (a direct audio link or a video/social page whose audio is extracted). */
  processFromUrl(url: string, options: AudioProcessFromUrlOptions = {}): Promise<VoiceAnalysisResponse> {
    return this.client.request<VoiceAnalysisResponse>({
      method: "POST",
      path: "/api/app/voice-analysis/process-from-url",
      json: {
        url,
        workflowType: options.workflowType,
        textInput: options.textInput,
        contextHints: options.contextHints,
      },
    });
  }

  /**
   * Queue audio files for AI voice detection in a later scheduled window, at the batch rate per
   * started minute of audio. Requires the `audio` scope and batch mode enabled for the account.
   *
   * Returns immediately with a batch ID — **no verdicts**. Every file is validated and measured
   * first, then credits are deducted on acceptance (`creditsCharged`, at `creditsPerMinute`) and
   * refunded for any file that ultimately fails.
   * Turnaround is up to a full processing window, so never put this where a person is waiting.
   */
  async submitBatch(files: FileInput[], options: AudioBatchSubmitOptions = {}): Promise<AudioBatchSubmitResponse> {
    if (files.length === 0) {
      throw new Error("submitBatch requires at least one audio file");
    }
    const form = new FormData();
    for (const file of files) {
      appendFile(form, "audioFiles", file);
    }
    if (options.externalId) form.append("externalId", options.externalId);

    return this.client.request<AudioBatchSubmitResponse>({
      method: "POST",
      path: "/api/app/voice-analysis/batches",
      form,
    });
  }

  /** Current status and counters for one batch. */
  getBatch(batchId: string): Promise<AudioBatchProgress> {
    return this.batches.get(batchId);
  }

  /** Your audio batches, newest first. */
  listBatches(options: BatchListOptions = {}): Promise<BatchSummaryPage> {
    return this.batches.list(options);
  }

  /**
   * The queue state of every file in a batch, in upload order, with each file's measured
   * `durationSeconds` and `creditsCharged`. No verdicts — those are on {@link batchResults}.
   */
  batchItems(batchId: string, options: BatchItemsOptions = {}): Promise<AudioBatchItemPage> {
    return this.batches.items(batchId, options);
  }

  /**
   * Per-file verdicts (`real` / `fake`) in upload order, available as each file finishes.
   * Match them to your inputs with `ordinal`. `confidence` is confidence in the stated verdict,
   * not the probability that the voice is AI-generated.
   */
  batchResults(batchId: string, options: BatchListOptions = {}): Promise<AudioBatchResultPage> {
    return this.batches.results(batchId, options);
  }

  /** Cancel the files still waiting and refund their credits. Files already running finish. */
  cancelBatch(batchId: string): Promise<BatchCancelResult> {
    return this.batches.cancel(batchId);
  }

  /**
   * Queue a batch and poll until it is terminal. **Rarely what you want**: a batch can take
   * hours, so prefer {@link Audio.submitBatch}, persist the ID, and collect results later.
   */
  async submitBatchAndWait(
    files: FileInput[],
    options: AudioBatchSubmitOptions & PollOptions = {},
  ): Promise<AudioBatchProgress> {
    const { intervalMs, timeoutMs, onPoll, ...submitOptions } = options;
    const { batchId } = await this.submitBatch(files, submitOptions);
    return this.batches.wait(batchId, { intervalMs, timeoutMs, onPoll });
  }

  /**
   * Read the credit balance and the live audio limits: what each workflow costs, which ones the
   * balance currently covers, max file size and the batch tier's rate and limits. AI detection is
   * priced per started minute: a clip costs `ceil(seconds / 60) × aiDetectionCostPerMinute`
   * (`batchCreditCostPerMinute` on the batch tier). Read these rather than hard-coding the
   * defaults — they are account settings and can change without an SDK release. Requires the
   * `audio` scope.
   */
  creditInfo(): Promise<VoiceAnalysisCreditInfo> {
    return this.client.request<VoiceAnalysisCreditInfo>({
      method: "GET",
      path: "/api/app/voice-analysis/credit-info",
    });
  }
}
