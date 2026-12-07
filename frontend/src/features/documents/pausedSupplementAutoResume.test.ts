import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  autoResumePausedSupplementJobs,
  discoverPausedSupplementJobs,
  markVisibleTabReturn,
  resetPausedSupplementAutoResumeState,
  subscribePausedSupplementResumeEvents,
  type PausedSupplementCandidate,
  type PausedSupplementResumeEvent,
} from './pausedSupplementAutoResume';
import type { PdfProcessingJob } from '../../services/weaviate';

const makePausedJob = (
  overrides: Partial<PausedSupplementCandidate> = {},
): PausedSupplementCandidate => ({
  job_id: 'job-paused-1',
  status: 'paused',
  updated_at: '2026-12-07T10:00:00Z',
  metadata: {
    job_kind: 'supplement_wait',
    pause_reason: 'auth_expired',
    supplements: [
      { provider_file_id: 'file-1', display_name: 'Supp_S1.pdf', state: 'waiting' },
    ],
  },
  ...overrides,
});

const makeResumedJob = (jobId = 'job-paused-1'): PdfProcessingJob => ({
  job_id: jobId,
  document_id: 'doc-1',
  user_id: 7,
  filename: 'paper.pdf',
  status: 'pending',
  current_stage: 'waiting_for_supplements',
  progress_percentage: 0,
  message: 'Resuming supplement wait',
  process_id: null,
  cancel_requested: false,
  error_message: null,
  metadata: {
    job_kind: 'supplement_wait',
    supplements: [
      { provider_file_id: 'file-1', display_name: 'Supp_S1.pdf', state: 'waiting' },
    ],
  },
  created_at: '2026-12-07T09:00:00Z',
  started_at: '2026-12-07T09:01:00Z',
  updated_at: '2026-12-07T10:05:00Z',
  completed_at: null,
});

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

const setVisibility = (value: 'visible' | 'hidden') => {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value,
  });
};

describe('pausedSupplementAutoResume', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-07T12:00:00Z'));
    setVisibility('visible');
    localStorage.clear();
    resetPausedSupplementAutoResumeState();
  });

  afterEach(() => {
    resetPausedSupplementAutoResumeState();
    localStorage.clear();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('auto-resumes paused supplement_wait and supplement_add jobs when visible and ignores non-paused or non-supplement jobs', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/job-wait/resume')) {
        return jsonResponse(makeResumedJob('job-wait'));
      }
      if (url.endsWith('/job-add/resume')) {
        return jsonResponse(makeResumedJob('job-add'));
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    const resumedJobs: PdfProcessingJob[] = [];
    const events: PausedSupplementResumeEvent[] = [];
    const unsubscribe = subscribePausedSupplementResumeEvents((event) => events.push(event));

    autoResumePausedSupplementJobs(
      [
        makePausedJob({ job_id: 'job-wait', metadata: { job_kind: 'supplement_wait' } }),
        makePausedJob({ job_id: 'job-add', metadata: { job_kind: 'supplement_add' } }),
        makePausedJob({ job_id: 'job-running', status: 'running' }),
        makePausedJob({ job_id: 'job-main', metadata: {} }),
      ],
      {
        userId: 'user-1',
        onResumed: (job) => resumedJobs.push(job),
      },
    );

    await vi.runAllTimersAsync();
    unsubscribe();

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/weaviate/pdf-jobs/job-wait/resume',
      expect.objectContaining({ method: 'POST', credentials: 'include' }),
    );
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/weaviate/pdf-jobs/job-add/resume',
      expect.objectContaining({ method: 'POST', credentials: 'include' }),
    );
    expect(resumedJobs.map((job) => job.job_id)).toEqual(['job-wait', 'job-add']);
    expect(events.filter((e) => e.type === 'resumed')).toHaveLength(2);
  });

  it('does not invoke resume while the tab is hidden and resumes once visible', async () => {
    setVisibility('hidden');
    const fetchMock = vi.fn(async () => jsonResponse(makeResumedJob('job-hidden')));
    vi.stubGlobal('fetch', fetchMock);

    const job = makePausedJob({ job_id: 'job-hidden' });
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    await vi.runAllTimersAsync();
    expect(fetchMock).not.toHaveBeenCalled();

    setVisibility('visible');
    markVisibleTabReturn();
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    await vi.runAllTimersAsync();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('deduplicates concurrent in-flight resume requests across repeated calls and respects cross-tab localStorage leases', async () => {
    let resolveResume!: (response: Response) => void;
    const fetchMock = vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          resolveResume = resolve;
        }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const job = makePausedJob({ job_id: 'job-dedup' });
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    resolveResume(jsonResponse(makeResumedJob('job-dedup')));
    await vi.advanceTimersByTimeAsync(0);

    // Stale paused snapshot during cooldown does not re-POST.
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Another tab holding an active lease suppresses a duplicate POST.
    localStorage.setItem(
      'ai-curation:paused-supplement-resume-lease:job-other-tab',
      JSON.stringify({
        tabId: 'remote-tab-id',
        snapshotKey: '2026-12-07T10:00:00Z',
        expiresAt: Date.now() + 10_000,
      }),
    );
    autoResumePausedSupplementJobs([makePausedJob({ job_id: 'job-other-tab' })], {
      userId: 'user-1',
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('handles 401 without looping, requires visible return plus backoff, and respects exponential backoff on transient errors', async () => {
    vi.stubEnv('VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS', '10000');
    vi.stubEnv('VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS', '40000');

    let calls = 0;
    const fetchMock = vi.fn(async () => {
      calls += 1;
      if (calls === 1) {
        return jsonResponse({ detail: 'Sign in to resume this supplement wait.' }, 401);
      }
      if (calls === 2) {
        return jsonResponse({ detail: 'Temporary upstream failure' }, 500);
      }
      return jsonResponse(makeResumedJob('job-auth'));
    });
    vi.stubGlobal('fetch', fetchMock);

    const job = makePausedJob({ job_id: 'job-auth' });

    // Attempt 1 -> 401
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Even after backoff passes, polling ticks without a fresh tab return do NOT hammer 401.
    await vi.advanceTimersByTimeAsync(15_000);
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Returning to a visible tab unlocks retry (and backoff already passed) -> Attempt 2 -> 500.
    markVisibleTabReturn();
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // Exponential backoff after 2nd failure is 20_000 ms (10_000 * 2^(2-1)).
    await vi.advanceTimersByTimeAsync(19_000);
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await vi.advanceTimersByTimeAsync(1_000);
    autoResumePausedSupplementJobs([job], { userId: 'user-1' });
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('stops retrying a 409 conflict snapshot, notifies onConflict, and allows a later pause snapshot to resume', async () => {
    let calls = 0;
    const fetchMock = vi.fn(async () => {
      calls += 1;
      if (calls === 1) {
        return jsonResponse({ detail: 'Only a paused supplement wait can be resumed.' }, 409);
      }
      return jsonResponse(makeResumedJob('job-conflict'));
    });
    vi.stubGlobal('fetch', fetchMock);

    const onConflict = vi.fn();
    const firstPause = makePausedJob({ job_id: 'job-conflict', updated_at: '2026-12-07T10:00:00Z' });

    autoResumePausedSupplementJobs([firstPause], { userId: 'user-1', onConflict });
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(onConflict).toHaveBeenCalledWith(
      'job-conflict',
      'Only a paused supplement wait can be resumed.',
    );

    // Same snapshot is never retried even after a long wait.
    await vi.advanceTimersByTimeAsync(600_000);
    autoResumePausedSupplementJobs([firstPause], { userId: 'user-1', onConflict });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // A later pause (new updated_at) IS eligible to resume again.
    const secondPause = makePausedJob({ job_id: 'job-conflict', updated_at: '2026-12-07T12:00:00Z' });
    autoResumePausedSupplementJobs([secondPause], { userId: 'user-1' });
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('pauses all auto-resume attempts on 503 document_source_import_disabled and cleans up timers on abort', async () => {
    vi.stubEnv('VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS', '5000');
    vi.stubEnv('VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS', '60000');

    const fetchMock = vi.fn(async () =>
      jsonResponse({ detail: { error: 'document_source_import_disabled' } }, 503),
    );
    vi.stubGlobal('fetch', fetchMock);

    autoResumePausedSupplementJobs([makePausedJob({ job_id: 'job-disabled-1' })], {
      userId: 'user-1',
    });
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Another paused job is also suppressed while import-disabled cooldown is active.
    autoResumePausedSupplementJobs([makePausedJob({ job_id: 'job-disabled-2' })], {
      userId: 'user-1',
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Reset and test abort cleans up request timeout timer immediately.
    await vi.runOnlyPendingTimersAsync();
    resetPausedSupplementAutoResumeState();
    const pendingFetch = vi.fn(
      (_input: RequestInfo | URL, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => {
            reject(Object.assign(new Error('Aborted'), { name: 'AbortError' }));
          });
        }),
    );
    vi.stubGlobal('fetch', pendingFetch);

    const callerController = new AbortController();
    autoResumePausedSupplementJobs([makePausedJob({ job_id: 'job-abort' })], {
      userId: 'user-1',
      signal: callerController.signal,
    });
    expect(vi.getTimerCount()).toBeGreaterThanOrEqual(1);

    callerController.abort();
    const abortedAt = Date.now();
    await vi.runOnlyPendingTimersAsync();
    // Node BroadcastChannel/setImmediate may advance fake timers by ~1ms; verify the 15s timeout was cancelled.
    expect(Date.now() - abortedAt).toBeLessThan(1000);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('prevents a 200 -> worker auth_expired loop until a fresh visible tab return plus backoff', async () => {
    vi.stubEnv('VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS', '10000');
    const fetchMock = vi.fn(async () => jsonResponse(makeResumedJob('job-auth-loop')));
    vi.stubGlobal('fetch', fetchMock);

    // First resume succeeds with HTTP 200.
    autoResumePausedSupplementJobs(
      [makePausedJob({ job_id: 'job-auth-loop', updated_at: '2026-12-07T10:00:00Z' })],
      { userId: 'user-1' },
    );
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Worker hits expired provider token and pauses again with a NEW updated_at while user stayed on tab.
    const rePaused = makePausedJob({
      job_id: 'job-auth-loop',
      updated_at: '2026-12-07T10:00:05Z',
      metadata: { job_kind: 'supplement_wait', pause_reason: 'auth_expired' },
    });
    autoResumePausedSupplementJobs([rePaused], { userId: 'user-1' });
    await vi.advanceTimersByTimeAsync(30_000);
    // Must NOT loop without a fresh visible return!
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Returning to the tab unlocks retry (backoff already elapsed).
    markVisibleTabReturn();
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('automatically schedules and runs a bounded visible-tab retry after a 503 failure without needing another poll', async () => {
    vi.stubEnv('VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS', '5000');
    let calls = 0;
    const fetchMock = vi.fn(async () => {
      calls += 1;
      if (calls === 1) {
        return jsonResponse({ detail: 'Service temporarily unavailable' }, 503);
      }
      return jsonResponse(makeResumedJob('job-auto-retry'));
    });
    vi.stubGlobal('fetch', fetchMock);

    const onResumed = vi.fn();
    autoResumePausedSupplementJobs([makePausedJob({ job_id: 'job-auto-retry' })], {
      userId: 'user-1',
      onResumed,
    });
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(onResumed).not.toHaveBeenCalled();

    // No second call to autoResumePausedSupplementJobs; scheduled retry fires at 5000ms.
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(onResumed).toHaveBeenCalledTimes(1);
  });

  it('coordinates simultaneous cross-tab contenders atomically when Web Locks API is available', async () => {
    const heldLocks = new Set<string>();
    const fakeLocks = {
      request: async (
        name: string,
        options: { ifAvailable?: boolean },
        cb: (lock: unknown | null) => Promise<void> | void,
      ) => {
        if (options.ifAvailable && heldLocks.has(name)) {
          await cb(null);
          return;
        }
        heldLocks.add(name);
        try {
          await cb({ name });
        } finally {
          heldLocks.delete(name);
        }
      },
    };
    const originalLocks = (navigator as Navigator & { locks?: unknown }).locks;
    Object.defineProperty(navigator, 'locks', { configurable: true, value: fakeLocks });

    try {
      let resolveResume!: (response: Response) => void;
      const fetchMock = vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            resolveResume = resolve;
          }),
      );
      vi.stubGlobal('fetch', fetchMock);

      const job = makePausedJob({ job_id: 'job-lock-race' });
      // Simulate two simultaneous contenders acquiring the same named Web Lock.
      autoResumePausedSupplementJobs([job], { userId: 'user-1' });
      // Second contender attempts the same lock while the first holds it.
      let secondLockGranted = false;
      await fakeLocks.request(
        'ai-curation:paused-supplement-resume-lock:job-lock-race',
        { ifAvailable: true },
        (lock) => {
          secondLockGranted = lock !== null;
        },
      );
      expect(secondLockGranted).toBe(false);
      expect(fetchMock).toHaveBeenCalledTimes(1);

      resolveResume(jsonResponse(makeResumedJob('job-lock-race')));
      await vi.advanceTimersByTimeAsync(0);
    } finally {
      Object.defineProperty(navigator, 'locks', { configurable: true, value: originalLocks });
    }
  });

  it('paginates GET /api/weaviate/pdf-jobs?status=paused in discoverPausedSupplementJobs', async () => {
    const page1Job = makePausedJob({ job_id: 'job-old-paused-1' });
    const page2Job = makePausedJob({ job_id: 'job-old-paused-2' });
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('offset=0')) {
        return jsonResponse({ jobs: [page1Job], total: 2, limit: 1, offset: 0 });
      }
      if (url.includes('offset=1')) {
        return jsonResponse({ jobs: [page2Job], total: 2, limit: 1, offset: 1 });
      }
      throw new Error(`Unexpected URL: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    const discovered = await discoverPausedSupplementJobs({ pageSize: 1 });
    expect(discovered.map((job) => job.job_id)).toEqual(['job-old-paused-1', 'job-old-paused-2']);
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      '/api/weaviate/pdf-jobs?status=paused&limit=1&offset=0',
      expect.objectContaining({ credentials: 'include' }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      '/api/weaviate/pdf-jobs?status=paused&limit=1&offset=1',
      expect.objectContaining({ credentials: 'include' }),
    );
  });
});
