import {
  PDF_JOB_LIMIT,
  getSupplementResumeLeaseMs,
  getSupplementResumeRetryInitialMs,
  getSupplementResumeRetryMaxMs,
  getSupplementResumeTimeoutMs,
} from './documentIntakeConfig';
import { getJobPauseReason, isPausedSupplementWaitJob } from './supplementProgress';
import { resumePdfJob, type PdfJobListResponse, type PdfProcessingJob } from '../../services/weaviate';

const RESUME_CHANNEL_NAME = 'ai-curation:paused-supplement-resume';
const RESUME_LEASE_PREFIX = 'ai-curation:paused-supplement-resume-lease:';
const RESUME_LOCK_PREFIX = 'ai-curation:paused-supplement-resume-lock:';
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
  /** True after this tab resumed the job until the user leaves/returns to a visible tab. */
  resumedWithoutTabReturn: boolean;
}

interface CrossTabLease {
  tabId: string;
  snapshotKey: string;
  expiresAt: number;
}

interface PendingRetryEntry {
  job: PausedSupplementCandidate;
  options?: AutoResumePausedJobsOptions;
  abortCleanup?: () => void;
}

interface NavigatorLocksLike {
  request: (
    name: string,
    options: { mode?: 'exclusive' | 'shared'; ifAvailable?: boolean },
    callback: (lock: unknown | null) => Promise<void> | void,
  ) => Promise<void>;
}

const inFlightControllers = new Map<string, AbortController>();
const stateByJobId = new Map<string, JobResumeState>();
const remoteLeasesByJobId = new Map<string, CrossTabLease>();
const scheduledRetryTimers = new Map<string, ReturnType<typeof setTimeout>>();
const pendingRetryEntries = new Map<string, PendingRetryEntry>();
const listeners = new Set<ResumeEventListener>();
let importDisabledUntilMs = 0;
let activeUserId: string | null = null;
let sharedChannel: BroadcastChannel | null = null;
let hiddenCleanupAttached = false;

function isDocumentVisible(): boolean {
  return typeof document === 'undefined' || document.visibilityState !== 'hidden';
}

function getSnapshotKey(job: PausedSupplementCandidate): string {
  return typeof job.updated_at === 'string' ? job.updated_at : '';
}

function getNavigatorLocks(): NavigatorLocksLike | null {
  if (typeof navigator === 'undefined') {
    return null;
  }
  const maybeLocks = (navigator as Navigator & { locks?: NavigatorLocksLike }).locks;
  return maybeLocks && typeof maybeLocks.request === 'function' ? maybeLocks : null;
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

function clearScheduledRetry(jobId: string): void {
  const timer = scheduledRetryTimers.get(jobId);
  if (timer !== undefined) {
    clearTimeout(timer);
    scheduledRetryTimers.delete(jobId);
  }
}

function clearPendingRetryEntry(jobId: string): void {
  clearScheduledRetry(jobId);
  const entry = pendingRetryEntries.get(jobId);
  if (entry) {
    entry.abortCleanup?.();
    pendingRetryEntries.delete(jobId);
  }
}

function handleDocumentHiddenForRetries(): void {
  if (isDocumentVisible()) {
    return;
  }
  for (const timer of scheduledRetryTimers.values()) {
    clearTimeout(timer);
  }
  scheduledRetryTimers.clear();
}

function ensureHiddenCleanupListener(): void {
  if (hiddenCleanupAttached || typeof document === 'undefined') {
    return;
  }
  document.addEventListener('visibilitychange', handleDocumentHiddenForRetries);
  hiddenCleanupAttached = true;
}

function detachHiddenCleanupListener(): void {
  if (!hiddenCleanupAttached || typeof document === 'undefined') {
    return;
  }
  document.removeEventListener('visibilitychange', handleDocumentHiddenForRetries);
  hiddenCleanupAttached = false;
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
        clearPendingRetryEntry(data.job.job_id);
        stateByJobId.set(data.job.job_id, {
          snapshotKey: data.snapshotKey,
          outcome: 'resumed',
          retryAfterMs: data.snapshotKey ? Number.POSITIVE_INFINITY : Date.now() + leaseMs,
          attempts: 0,
          awaitingTabReturn: false,
          resumedWithoutTabReturn: true,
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
        clearPendingRetryEntry(data.jobId);
        stateByJobId.set(data.jobId, {
          snapshotKey: data.snapshotKey,
          outcome: 'conflict',
          retryAfterMs: Number.POSITIVE_INFINITY,
          attempts: 0,
          awaitingTabReturn: false,
          resumedWithoutTabReturn: false,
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

function recordPendingRetryEntry(
  job: PausedSupplementCandidate,
  options?: AutoResumePausedJobsOptions,
): void {
  const jobId = job.job_id;
  const previous = pendingRetryEntries.get(jobId);
  previous?.abortCleanup?.();

  let abortCleanup: (() => void) | undefined;
  const signal = options?.signal;
  if (signal) {
    const onAbort = () => {
      clearPendingRetryEntry(jobId);
    };
    signal.addEventListener('abort', onAbort, { once: true });
    abortCleanup = () => signal.removeEventListener('abort', onAbort);
  }
  pendingRetryEntries.set(jobId, { job, options, abortCleanup });
}

function scheduleRetryAt(
  job: PausedSupplementCandidate,
  retryAtMs: number,
  options?: AutoResumePausedJobsOptions,
): void {
  if (!Number.isFinite(retryAtMs) || !isDocumentVisible() || options?.signal?.aborted) {
    return;
  }
  const jobId = job.job_id;
  recordPendingRetryEntry(job, options);
  clearScheduledRetry(jobId);
  ensureHiddenCleanupListener();

  const delayMs = Math.max(0, retryAtMs - Date.now());
  const timer = setTimeout(() => {
    scheduledRetryTimers.delete(jobId);
    const entry = pendingRetryEntries.get(jobId);
    if (!entry || !isDocumentVisible() || entry.options?.signal?.aborted) {
      return;
    }
    autoResumePausedSupplementJobs([entry.job], entry.options);
  }, delayMs);
  scheduledRetryTimers.set(jobId, timer);
}

type EligibilityDecision =
  | { kind: 'eligible' }
  | { kind: 'defer'; retryAtMs: number }
  | { kind: 'skip' };

function evaluateJobEligibility(
  job: PausedSupplementCandidate,
  snapshotKey: string,
  now: number,
): EligibilityDecision {
  const jobId = job.job_id;
  if (inFlightControllers.has(jobId)) {
    return { kind: 'skip' };
  }
  if (now < importDisabledUntilMs) {
    return { kind: 'defer', retryAtMs: importDisabledUntilMs };
  }
  if (hasActiveRemoteLease(jobId, snapshotKey, now)) {
    return { kind: 'skip' };
  }

  const existing = stateByJobId.get(jobId);
  if (!existing) {
    return { kind: 'eligible' };
  }

  if (existing.snapshotKey !== snapshotKey) {
    // If this tab just resumed the job and the worker immediately paused again with
    // `auth_expired` before the user left/returned, gate further retries on a fresh
    // tab return plus backoff instead of looping with the same expired provider token.
    if (
      existing.outcome === 'resumed'
      && existing.resumedWithoutTabReturn
      && getJobPauseReason(job) === 'auth_expired'
    ) {
      const attempts = existing.attempts + 1;
      stateByJobId.set(jobId, {
        snapshotKey,
        outcome: 'unauthorized',
        retryAfterMs: now + computeBackoffMs(attempts),
        attempts,
        awaitingTabReturn: true,
        resumedWithoutTabReturn: false,
      });
      return { kind: 'skip' };
    }
    stateByJobId.delete(jobId);
    return { kind: 'eligible' };
  }

  if (existing.outcome === 'conflict' || existing.outcome === 'not_found') {
    return { kind: 'skip' };
  }
  if (existing.outcome === 'resumed') {
    if (!Number.isFinite(existing.retryAfterMs)) {
      return { kind: 'skip' };
    }
    return now >= existing.retryAfterMs
      ? { kind: 'eligible' }
      : { kind: 'skip' };
  }
  if (existing.outcome === 'unauthorized' && existing.awaitingTabReturn) {
    return { kind: 'skip' };
  }
  if (now < existing.retryAfterMs) {
    return { kind: 'defer', retryAtMs: existing.retryAfterMs };
  }
  return { kind: 'eligible' };
}

export interface AutoResumePausedJobsOptions {
  userId?: string | null;
  signal?: AbortSignal;
  onResumed?: (job: PdfProcessingJob) => void;
  onConflict?: (jobId: string, message: string) => void;
}

/**
 * Paginate `GET /api/weaviate/pdf-jobs?status=paused` without triggering global 401
 * redirects so paused waits older than page one of unfiltered job history are still found.
 */
export async function discoverPausedSupplementJobs(
  options?: { signal?: AbortSignal; pageSize?: number },
): Promise<PdfProcessingJob[]> {
  const pageSize = options?.pageSize ?? PDF_JOB_LIMIT;
  const paused: PdfProcessingJob[] = [];
  let offset = 0;
  let hasMore = true;

  while (hasMore) {
    if (options?.signal?.aborted) {
      return [];
    }
    const query = new URLSearchParams({
      status: 'paused',
      limit: String(pageSize),
      offset: String(offset),
    });
    const response = await fetch(`/api/weaviate/pdf-jobs?${query.toString()}`, {
      credentials: 'include',
      signal: options?.signal,
    });
    if (!response.ok) {
      return paused;
    }
    const payload = (await response.json()) as Partial<PdfJobListResponse> | null;
    const pageJobs = Array.isArray(payload?.jobs) ? payload.jobs : [];
    for (const job of pageJobs) {
      if (isPausedSupplementWaitJob(job)) {
        paused.push(job);
      }
    }
    offset += pageJobs.length;
    const total = typeof payload?.total === 'number' ? payload.total : pageJobs.length;
    hasMore = pageJobs.length > 0 && offset < total;
  }

  return paused;
}

/**
 * Mark that the curator just returned to a visible AI Curation tab (via visibilitychange or
 * window focus), unlocking 401-gated paused jobs and scheduling/triggering deferred retries.
 */
export function markVisibleTabReturn(): void {
  if (!isDocumentVisible()) {
    return;
  }
  const now = Date.now();
  for (const [jobId, state] of stateByJobId.entries()) {
    if (state.outcome === 'resumed' && state.resumedWithoutTabReturn) {
      state.resumedWithoutTabReturn = false;
    }
    if (state.outcome === 'unauthorized' && state.awaitingTabReturn) {
      state.awaitingTabReturn = false;
    }
    const pending = pendingRetryEntries.get(jobId);
    if (!pending || pending.options?.signal?.aborted) {
      continue;
    }
    if (state.outcome === 'unauthorized' || state.outcome === 'transient_error') {
      if (now >= state.retryAfterMs) {
        clearScheduledRetry(jobId);
        autoResumePausedSupplementJobs([pending.job], pending.options);
      } else {
        scheduleRetryAt(pending.job, state.retryAfterMs, pending.options);
      }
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

async function runSingleJobResume(
  job: PausedSupplementCandidate,
  snapshotKey: string,
  options?: AutoResumePausedJobsOptions,
): Promise<void> {
  const jobId = job.job_id;
  if (inFlightControllers.has(jobId) || !isDocumentVisible() || options?.signal?.aborted) {
    return;
  }
  const now = Date.now();
  if (hasActiveRemoteLease(jobId, snapshotKey, now)) {
    return;
  }

  const leaseMs = getSupplementResumeLeaseMs();
  const timeoutMs = getSupplementResumeTimeoutMs();
  const controller = new AbortController();
  inFlightControllers.set(jobId, controller);
  clearScheduledRetry(jobId);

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

  try {
    const result = await resumePdfJob(jobId, { signal: controller.signal });
    if (options?.signal?.aborted) {
      return;
    }
    const finishedAt = Date.now();

    if (result.kind === 'resumed') {
      clearPendingRetryEntry(jobId);
      const previous = stateByJobId.get(jobId);
      stateByJobId.set(jobId, {
        snapshotKey,
        outcome: 'resumed',
        retryAfterMs: snapshotKey ? Number.POSITIVE_INFINITY : finishedAt + leaseMs,
        attempts: previous && previous.snapshotKey === snapshotKey ? previous.attempts : 0,
        awaitingTabReturn: false,
        resumedWithoutTabReturn: true,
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
      clearPendingRetryEntry(jobId);
      stateByJobId.set(jobId, {
        snapshotKey,
        outcome: 'conflict',
        retryAfterMs: Number.POSITIVE_INFINITY,
        attempts: 0,
        awaitingTabReturn: false,
        resumedWithoutTabReturn: false,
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
      clearPendingRetryEntry(jobId);
      stateByJobId.set(jobId, {
        snapshotKey,
        outcome: 'not_found',
        retryAfterMs: Number.POSITIVE_INFINITY,
        attempts: 0,
        awaitingTabReturn: false,
        resumedWithoutTabReturn: false,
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
      scheduleRetryAt(job, importDisabledUntilMs, options);
      return;
    }

    const previous = stateByJobId.get(jobId);
    const attempts =
      previous && previous.snapshotKey === snapshotKey ? previous.attempts + 1 : 1;
    const delayMs = computeBackoffMs(attempts);
    const retryAtMs = finishedAt + delayMs;

    if (result.kind === 'unauthorized') {
      stateByJobId.set(jobId, {
        snapshotKey,
        outcome: 'unauthorized',
        retryAfterMs: retryAtMs,
        attempts,
        awaitingTabReturn: true,
        resumedWithoutTabReturn: false,
      });
      recordPendingRetryEntry(job, options);
      return;
    }

    stateByJobId.set(jobId, {
      snapshotKey,
      outcome: 'transient_error',
      retryAfterMs: retryAtMs,
      attempts,
      awaitingTabReturn: false,
      resumedWithoutTabReturn: false,
    });
    scheduleRetryAt(job, retryAtMs, options);
  } catch (error) {
    if (options?.signal?.aborted) {
      return;
    }
    const isAbortError =
      typeof error === 'object' && error !== null && 'name' in error && error.name === 'AbortError';
    if (timedOut || !isAbortError) {
      const finishedAt = Date.now();
      const previous = stateByJobId.get(jobId);
      const attempts =
        previous && previous.snapshotKey === snapshotKey ? previous.attempts + 1 : 1;
      const retryAtMs = finishedAt + computeBackoffMs(attempts);
      stateByJobId.set(jobId, {
        snapshotKey,
        outcome: 'transient_error',
        retryAfterMs: retryAtMs,
        attempts,
        awaitingTabReturn: false,
        resumedWithoutTabReturn: false,
      });
      scheduleRetryAt(job, retryAtMs, options);
    }
  } finally {
    clearTimeout(timeoutId);
    options?.signal?.removeEventListener('abort', handleCallerAbort);
    if (inFlightControllers.get(jobId) === controller) {
      inFlightControllers.delete(jobId);
    }
    clearOwnStorageLease(jobId);
  }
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
  const locks = getNavigatorLocks();

  for (const job of pausedJobs) {
    const jobId = job.job_id;
    const snapshotKey = getSnapshotKey(job);
    const decision = evaluateJobEligibility(job, snapshotKey, now);
    if (decision.kind === 'skip') {
      const existing = stateByJobId.get(jobId);
      if (existing?.outcome === 'unauthorized' && existing.awaitingTabReturn) {
        recordPendingRetryEntry(job, options);
      }
      continue;
    }
    if (decision.kind === 'defer') {
      scheduleRetryAt(job, decision.retryAtMs, options);
      continue;
    }

    if (locks) {
      void locks.request(
        `${RESUME_LOCK_PREFIX}${jobId}`,
        { mode: 'exclusive', ifAvailable: true },
        async (lock) => {
          if (!lock) {
            return;
          }
          await runSingleJobResume(job, snapshotKey, options);
        },
      );
    } else {
      void runSingleJobResume(job, snapshotKey, options);
    }
  }
}

/** Abort any in-flight auto-resume requests and clear in-memory backoff state (logout / tests). */
export function resetPausedSupplementAutoResumeState(): void {
  for (const [jobId, controller] of inFlightControllers.entries()) {
    controller.abort();
    clearOwnStorageLease(jobId);
  }
  inFlightControllers.clear();
  for (const jobId of Array.from(pendingRetryEntries.keys())) {
    clearPendingRetryEntry(jobId);
  }
  for (const timer of scheduledRetryTimers.values()) {
    clearTimeout(timer);
  }
  scheduledRetryTimers.clear();
  detachHiddenCleanupListener();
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
