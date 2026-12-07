import {
  getSupplementResumeLeaseMs,
  getSupplementResumeRetryInitialMs,
  getSupplementResumeRetryMaxMs,
  getSupplementResumeTimeoutMs,
} from './documentIntakeConfig';
import { isPausedSupplementWaitJob } from './supplementProgress';
import { resumePdfJob, type PdfProcessingJob } from '../../services/weaviate';

const RESUME_CHANNEL_NAME = 'ai-curation:paused-supplement-resume';
const RESUME_LEASE_PREFIX = 'ai-curation:paused-supplement-resume-lease:';
const TAB_ID =
  typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `tab-${Date.now()}-${Math.random().toString(36).slice(2)}`;

export interface PausedSupplementCandidate {
  job_id: string;
  status?: string | null;
  metadata?: Record<string, unknown> | null;
  updated_at?: string | null;
}

export type PausedSupplementResumeEvent =
  | { type: 'resumed'; job: PdfProcessingJob }
  | { type: 'conflict'; jobId: string; message: string };

type ResumeEventListener = (event: PausedSupplementResumeEvent) => void;

type BroadcastPayload =
  | {
      type: 'attempting';
      jobId: string;
      snapshotKey: string;
      expiresAt: number;
      senderId: string;
    }
  | {
      type: 'resumed';
      job: PdfProcessingJob;
      snapshotKey: string;
      senderId: string;
    }
  | {
      type: 'conflict';
      jobId: string;
      snapshotKey: string;
      message: string;
      senderId: string;
    }
  | {
      type: 'import_disabled';
      untilMs: number;
      senderId: string;
    };

interface JobResumeState {
  snapshotKey: string;
  outcome: 'resumed' | 'unauthorized' | 'conflict' | 'not_found' | 'transient_error';
  retryAfterMs: number;
  attempts: number;
  awaitingTabReturn: boolean;
}

interface CrossTabLease {
  tabId: string;
  snapshotKey: string;
  expiresAt: number;
}

const inFlightControllers = new Map<string, AbortController>();
const stateByJobId = new Map<string, JobResumeState>();
const remoteLeasesByJobId = new Map<string, CrossTabLease>();
const listeners = new Set<ResumeEventListener>();
let importDisabledUntilMs = 0;
let activeUserId: string | null = null;
let sharedChannel: BroadcastChannel | null = null;

function isDocumentVisible(): boolean {
  return typeof document === 'undefined' || document.visibilityState !== 'hidden';
}

function getSnapshotKey(job: PausedSupplementCandidate): string {
  return typeof job.updated_at === 'string' ? job.updated_at : '';
}

function notifyListeners(event: PausedSupplementResumeEvent): void {
  for (const listener of Array.from(listeners)) {
    try {
      listener(event);
    } catch {
      // Isolate subscriber errors so other surfaces still update.
    }
  }
}

function ensureChannel(): BroadcastChannel | null {
  if (sharedChannel !== null) {
    return sharedChannel;
  }
  if (typeof BroadcastChannel === 'undefined') {
    return null;
  }
  try {
    const channel = new BroadcastChannel(RESUME_CHANNEL_NAME);
    channel.addEventListener('message', (event: MessageEvent<unknown>) => {
      const data = event.data as Partial<BroadcastPayload> | null;
      if (!data || data.senderId === TAB_ID) {
        return;
      }
      if (
        data.type === 'attempting'
        && typeof data.jobId === 'string'
        && typeof data.snapshotKey === 'string'
        && typeof data.expiresAt === 'number'
      ) {
        remoteLeasesByJobId.set(data.jobId, {
          tabId: data.senderId ?? 'other-tab',
          snapshotKey: data.snapshotKey,
          expiresAt: data.expiresAt,
        });
        return;
      }
      if (
        data.type === 'resumed'
        && data.job
        && typeof data.job.job_id === 'string'
        && typeof data.snapshotKey === 'string'
      ) {
        const leaseMs = getSupplementResumeLeaseMs();
        remoteLeasesByJobId.delete(data.job.job_id);
        stateByJobId.set(data.job.job_id, {
          snapshotKey: data.snapshotKey,
          outcome: 'resumed',
          retryAfterMs: Date.now() + leaseMs,
          attempts: 0,
          awaitingTabReturn: false,
        });
        notifyListeners({ type: 'resumed', job: data.job });
        return;
      }
      if (
        data.type === 'conflict'
        && typeof data.jobId === 'string'
        && typeof data.snapshotKey === 'string'
      ) {
        remoteLeasesByJobId.delete(data.jobId);
        stateByJobId.set(data.jobId, {
          snapshotKey: data.snapshotKey,
          outcome: 'conflict',
          retryAfterMs: Number.POSITIVE_INFINITY,
          attempts: 0,
          awaitingTabReturn: false,
        });
        notifyListeners({
          type: 'conflict',
          jobId: data.jobId,
          message: typeof data.message === 'string' ? data.message : '',
        });
        return;
      }
      if (data.type === 'import_disabled' && typeof data.untilMs === 'number') {
        importDisabledUntilMs = Math.max(importDisabledUntilMs, data.untilMs);
      }
    });
    sharedChannel = channel;
    return channel;
  } catch {
    return null;
  }
}

function postBroadcast(payload: BroadcastPayload): void {
  const channel = ensureChannel();
  if (!channel) {
    return;
  }
  try {
    channel.postMessage(payload);
  } catch {
    // Ignore environments where BroadcastChannel messaging fails.
  }
}

function readStorageLease(jobId: string): CrossTabLease | null {
  try {
    const raw = window.localStorage.getItem(`${RESUME_LEASE_PREFIX}${jobId}`);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw) as Partial<CrossTabLease> | null;
    if (
      parsed
      && typeof parsed.tabId === 'string'
      && typeof parsed.snapshotKey === 'string'
      && typeof parsed.expiresAt === 'number'
    ) {
      return {
        tabId: parsed.tabId,
        snapshotKey: parsed.snapshotKey,
        expiresAt: parsed.expiresAt,
      };
    }
  } catch {
    // Ignore unavailable or restricted localStorage.
  }
  return null;
}

function writeStorageLease(jobId: string, lease: CrossTabLease): void {
  try {
    window.localStorage.setItem(`${RESUME_LEASE_PREFIX}${jobId}`, JSON.stringify(lease));
  } catch {
    // Ignore unavailable or restricted localStorage.
  }
}

function clearOwnStorageLease(jobId: string): void {
  try {
    const existing = readStorageLease(jobId);
    if (existing && existing.tabId === TAB_ID) {
      window.localStorage.removeItem(`${RESUME_LEASE_PREFIX}${jobId}`);
    }
  } catch {
    // Ignore unavailable or restricted localStorage.
  }
}

function hasActiveRemoteLease(jobId: string, snapshotKey: string, now: number): boolean {
  const remote = remoteLeasesByJobId.get(jobId);
  if (remote) {
    if (remote.expiresAt <= now) {
      remoteLeasesByJobId.delete(jobId);
    } else if (remote.tabId !== TAB_ID && remote.snapshotKey === snapshotKey) {
      return true;
    }
  }

  const stored = readStorageLease(jobId);
  if (stored && stored.expiresAt > now && stored.tabId !== TAB_ID && stored.snapshotKey === snapshotKey) {
    return true;
  }
  return false;
}

function computeBackoffMs(attempts: number): number {
  const initialMs = getSupplementResumeRetryInitialMs();
  const maxMs = Math.max(initialMs, getSupplementResumeRetryMaxMs());
  const exponent = Math.max(0, Math.min(attempts - 1, 10));
  return Math.min(maxMs, initialMs * (2 ** exponent));
}

function isJobEligibleForResume(
  jobId: string,
  snapshotKey: string,
  now: number,
): boolean {
  if (inFlightControllers.has(jobId)) {
    return false;
  }
  if (now < importDisabledUntilMs) {
    return false;
  }
  if (hasActiveRemoteLease(jobId, snapshotKey, now)) {
    return false;
  }

  const existing = stateByJobId.get(jobId);
  if (!existing) {
    return true;
  }
  // A newer updated_at means the job paused again in a later attempt and is eligible again.
  if (existing.snapshotKey !== snapshotKey) {
    stateByJobId.delete(jobId);
    return true;
  }
  if (existing.outcome === 'conflict' || existing.outcome === 'not_found') {
    return false;
  }
  if (existing.outcome === 'unauthorized' && existing.awaitingTabReturn) {
    return false;
  }
  return now >= existing.retryAfterMs;
}

export interface AutoResumePausedJobsOptions {
  userId?: string | null;
  signal?: AbortSignal;
  onResumed?: (job: PdfProcessingJob) => void;
  onConflict?: (jobId: string, message: string) => void;
}

/**
 * Mark that the curator just returned to a visible AI Curation tab (via visibilitychange or
 * window focus), unlocking 401-gated paused jobs for retry once their backoff cooldown passes.
 */
export function markVisibleTabReturn(): void {
  if (!isDocumentVisible()) {
    return;
  }
  for (const state of stateByJobId.values()) {
    if (state.outcome === 'unauthorized' && state.awaitingTabReturn) {
      state.awaitingTabReturn = false;
    }
  }
}

/**
 * Subscribe to cross-surface and cross-tab paused supplement resume outcomes so visible UI
 * views refresh immediately when any surface resumes or reconciles a paused wait.
 */
export function subscribePausedSupplementResumeEvents(
  listener: ResumeEventListener,
): () => void {
  ensureChannel();
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/**
 * Automatically invoke `POST /api/weaviate/pdf-jobs/{job_id}/resume` for any eligible paused
 * supplement wait jobs when the current browser tab is visible.
 */
export function autoResumePausedSupplementJobs(
  jobs: ReadonlyArray<PausedSupplementCandidate>,
  options?: AutoResumePausedJobsOptions,
): void {
  if (options?.userId !== undefined) {
    if (options.userId === null) {
      resetPausedSupplementAutoResumeState();
      return;
    }
    if (activeUserId !== null && activeUserId !== options.userId) {
      resetPausedSupplementAutoResumeState();
    }
    activeUserId = options.userId;
  }

  if (!isDocumentVisible() || options?.signal?.aborted) {
    return;
  }

  const pausedJobs = jobs.filter(isPausedSupplementWaitJob);
  if (pausedJobs.length === 0) {
    return;
  }

  ensureChannel();
  const now = Date.now();
  const leaseMs = getSupplementResumeLeaseMs();
  const timeoutMs = getSupplementResumeTimeoutMs();

  for (const job of pausedJobs) {
    const jobId = job.job_id;
    const snapshotKey = getSnapshotKey(job);
    if (!isJobEligibleForResume(jobId, snapshotKey, now)) {
      continue;
    }

    const controller = new AbortController();
    inFlightControllers.set(jobId, controller);

    const leaseExpiresAt = now + leaseMs;
    writeStorageLease(jobId, { tabId: TAB_ID, snapshotKey, expiresAt: leaseExpiresAt });
    postBroadcast({
      type: 'attempting',
      jobId,
      snapshotKey,
      expiresAt: leaseExpiresAt,
      senderId: TAB_ID,
    });

    let timedOut = false;
    const timeoutId = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);

    const handleCallerAbort = () => {
      clearTimeout(timeoutId);
      controller.abort();
    };
    options?.signal?.addEventListener('abort', handleCallerAbort, { once: true });

    void (async () => {
      try {
        const result = await resumePdfJob(jobId, { signal: controller.signal });
        if (options?.signal?.aborted) {
          return;
        }
        const finishedAt = Date.now();

        if (result.kind === 'resumed') {
          stateByJobId.set(jobId, {
            snapshotKey,
            outcome: 'resumed',
            retryAfterMs: finishedAt + leaseMs,
            attempts: 0,
            awaitingTabReturn: false,
          });
          postBroadcast({
            type: 'resumed',
            job: result.job,
            snapshotKey,
            senderId: TAB_ID,
          });
          options?.onResumed?.(result.job);
          notifyListeners({ type: 'resumed', job: result.job });
          return;
        }

        if (result.kind === 'conflict') {
          stateByJobId.set(jobId, {
            snapshotKey,
            outcome: 'conflict',
            retryAfterMs: Number.POSITIVE_INFINITY,
            attempts: 0,
            awaitingTabReturn: false,
          });
          postBroadcast({
            type: 'conflict',
            jobId,
            snapshotKey,
            message: result.message,
            senderId: TAB_ID,
          });
          options?.onConflict?.(jobId, result.message);
          notifyListeners({ type: 'conflict', jobId, message: result.message });
          return;
        }

        if (result.kind === 'not_found') {
          stateByJobId.set(jobId, {
            snapshotKey,
            outcome: 'not_found',
            retryAfterMs: Number.POSITIVE_INFINITY,
            attempts: 0,
            awaitingTabReturn: false,
          });
          return;
        }

        if (result.kind === 'import_disabled') {
          const disabledUntil = finishedAt + Math.max(
            getSupplementResumeRetryInitialMs(),
            getSupplementResumeRetryMaxMs(),
          );
          importDisabledUntilMs = Math.max(importDisabledUntilMs, disabledUntil);
          postBroadcast({
            type: 'import_disabled',
            untilMs: importDisabledUntilMs,
            senderId: TAB_ID,
          });
          return;
        }

        const previous = stateByJobId.get(jobId);
        const attempts =
          previous && previous.snapshotKey === snapshotKey ? previous.attempts + 1 : 1;
        const delayMs = computeBackoffMs(attempts);

        if (result.kind === 'unauthorized') {
          stateByJobId.set(jobId, {
            snapshotKey,
            outcome: 'unauthorized',
            retryAfterMs: finishedAt + delayMs,
            attempts,
            awaitingTabReturn: true,
          });
          return;
        }

        stateByJobId.set(jobId, {
          snapshotKey,
          outcome: 'transient_error',
          retryAfterMs: finishedAt + delayMs,
          attempts,
          awaitingTabReturn: false,
        });
      } catch (error) {
        if (options?.signal?.aborted) {
          return;
        }
        if (timedOut) {
          const finishedAt = Date.now();
          const previous = stateByJobId.get(jobId);
          const attempts =
            previous && previous.snapshotKey === snapshotKey ? previous.attempts + 1 : 1;
          stateByJobId.set(jobId, {
            snapshotKey,
            outcome: 'transient_error',
            retryAfterMs: finishedAt + computeBackoffMs(attempts),
            attempts,
            awaitingTabReturn: false,
          });
          return;
        }
        if (!(typeof error === 'object' && error !== null && 'name' in error && error.name === 'AbortError')) {
          const finishedAt = Date.now();
          const previous = stateByJobId.get(jobId);
          const attempts =
            previous && previous.snapshotKey === snapshotKey ? previous.attempts + 1 : 1;
          stateByJobId.set(jobId, {
            snapshotKey,
            outcome: 'transient_error',
            retryAfterMs: finishedAt + computeBackoffMs(attempts),
            attempts,
            awaitingTabReturn: false,
          });
        }
      } finally {
        clearTimeout(timeoutId);
        options?.signal?.removeEventListener('abort', handleCallerAbort);
        if (inFlightControllers.get(jobId) === controller) {
          inFlightControllers.delete(jobId);
        }
        clearOwnStorageLease(jobId);
      }
    })();
  }
}

/** Abort any in-flight auto-resume requests and clear in-memory backoff state (logout / tests). */
export function resetPausedSupplementAutoResumeState(): void {
  for (const [jobId, controller] of inFlightControllers.entries()) {
    controller.abort();
    clearOwnStorageLease(jobId);
  }
  inFlightControllers.clear();
  stateByJobId.clear();
  remoteLeasesByJobId.clear();
  importDisabledUntilMs = 0;
  activeUserId = null;
  if (sharedChannel !== null && listeners.size === 0) {
    try {
      sharedChannel.close();
    } catch {
      // Ignore close failures in restricted environments.
    }
    sharedChannel = null;
  }
}
