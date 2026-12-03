"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const {
  isTransientCheckListError,
  listCheckRunsWithRetry,
  waitForRequiredChecks,
} = require(path.resolve(__dirname, "../testing/agent_pr_gate_wait_checks.cjs"));

function pageResponse(checkRuns, { status = 200, headers = {}, totalCount } = {}) {
  const data = { check_runs: checkRuns };
  if (totalCount !== undefined) {
    data.total_count = totalCount;
  }
  return { status, headers, data };
}

function createHarness(responses, envOverrides = {}) {
  let nowMs = 1_700_000_000_000;
  const sleeps = [];
  const logs = { info: [], warning: [], failed: [] };
  const pagesRequested = [];
  let callCount = 0;

  const github = {
    rest: {
      checks: {
        async listForRef(params) {
          assert.equal(params.owner, "alliance-genome");
          assert.equal(params.repo, "agr_ai_curation");
          assert.equal(params.ref, "deadbeef1234");
          assert.equal(params.per_page, 100);
          pagesRequested.push(params.page);

          const index = callCount;
          callCount += 1;
          const entry = index < responses.length ? responses[index] : responses[responses.length - 1];
          const next =
            typeof entry === "function"
              ? await entry({ callIndex: index, nowMs, params })
              : entry;
          if (next && next.__throw) {
            throw next.error;
          }
          if (next && next.__rawResponse) {
            return next.value;
          }
          if (Array.isArray(next)) {
            return pageResponse(next);
          }
          return next;
        },
      },
    },
  };

  const context = {
    repo: { owner: "alliance-genome", repo: "agr_ai_curation" },
    payload: { pull_request: { head: { sha: "deadbeef1234" } } },
  };

  const core = {
    info(msg) {
      logs.info.push(msg);
    },
    warning(msg) {
      logs.warning.push(msg);
    },
    setFailed(msg) {
      logs.failed.push(msg);
    },
  };

  const env = {
    REQUIRED_CHECKS: "Backend Unit Tests,Frontend Tests",
    CHECK_DISCOVERY_TIMEOUT_SECONDS: "180",
    CHECK_WAIT_TIMEOUT_SECONDS: "7200",
    CHECK_POLL_INTERVAL_SECONDS: "20",
    CHECK_LIST_MAX_RETRIES: "3",
    CHECK_LIST_RETRY_BACKOFF_SECONDS: "5",
    CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS: "30",
    ...envOverrides,
  };

  const now = () => nowMs;
  const sleep = async (ms) => {
    sleeps.push(ms);
    nowMs += ms;
  };

  return {
    github,
    context,
    core,
    env,
    now,
    sleep,
    sleeps,
    logs,
    pagesRequested,
    getCallCount: () => callCount,
    getNowMs: () => nowMs,
    advanceTime: (ms) => {
      nowMs += ms;
    },
  };
}

function httpError(status, message = `HTTP ${status}`, useResponseField = false) {
  const err = new Error(message);
  if (useResponseField) {
    err.response = { status };
  } else {
    err.status = status;
    err.response = { status };
  }
  return { __throw: true, error: err };
}

function networkError({ code, causeCode, message = "fetch failed" }) {
  const err = new TypeError(message);
  if (code) {
    err.code = code;
  }
  if (causeCode) {
    err.cause = { code: causeCode };
  }
  return { __throw: true, error: err };
}

function passingRuns() {
  return [
    {
      name: "Backend Unit Tests",
      status: "completed",
      conclusion: "success",
      started_at: "2026-12-03T12:00:00Z",
    },
    {
      name: "Frontend Tests",
      status: "completed",
      conclusion: "skipped",
      started_at: "2026-12-03T12:00:05Z",
    },
  ];
}

test("1. retries transient HTTP 500/502/503/504 with capped exponential backoff, warns, and passes", async () => {
  const harness = createHarness(
    [
      httpError(500, "Internal Server Error"),
      httpError(502, "Bad Gateway", true),
      httpError(503, "Service Unavailable"),
      httpError(504, "Gateway Timeout"),
      passingRuns(),
    ],
    {
      CHECK_LIST_MAX_RETRIES: "4",
      CHECK_LIST_RETRY_BACKOFF_SECONDS: "5",
      CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS: "30",
    }
  );

  const result = await waitForRequiredChecks(harness);

  assert.deepEqual(result, { ok: true, reason: "checks_passed" });
  assert.equal(harness.getCallCount(), 5);
  assert.deepEqual(harness.sleeps, [5000, 10000, 20000, 30000]);
  assert.equal(harness.logs.failed.length, 0);
  assert.equal(harness.logs.warning.length, 4);
  assert.match(harness.logs.warning[0], /attempt 1\/5, status=500.*retrying in 5s/);
  assert.match(harness.logs.warning[1], /attempt 2\/5, status=502.*retrying in 10s/);
  assert.match(harness.logs.warning[2], /attempt 3\/5, status=503.*retrying in 20s/);
  assert.match(harness.logs.warning[3], /attempt 4\/5, status=504.*retrying in 30s/);
});

test("2. retries transient Node/undici network errors on err.cause.code and err.code and recovers", async () => {
  const harness = createHarness([
    networkError({ causeCode: "ECONNRESET" }),
    networkError({ causeCode: "UND_ERR_SOCKET" }),
    networkError({ code: "ETIMEDOUT", message: "socket timed out" }),
    passingRuns(),
  ]);

  const result = await waitForRequiredChecks(harness);

  assert.deepEqual(result, { ok: true, reason: "checks_passed" });
  assert.equal(harness.getCallCount(), 4);
  assert.deepEqual(harness.sleeps, [5000, 10000, 20000]);
  assert.equal(harness.logs.failed.length, 0);
  assert.equal(harness.logs.warning.length, 3);
  assert.match(harness.logs.warning[0], /code=ECONNRESET/);
  assert.match(harness.logs.warning[1], /code=UND_ERR_SOCKET/);
  assert.match(harness.logs.warning[2], /code=ETIMEDOUT/);
});

test("2b. preserves original transport error and HTTP status across Octokit synthetic-500 wrapper", async () => {
  function createOctokitBoundaryHarness(fetchActions) {
    let nowMs = 1_700_000_000_000;
    const sleeps = [];
    const logs = { info: [], warning: [], failed: [] };
    let callCount = 0;

    const baseFetch = async () => {
      const idx = callCount;
      callCount += 1;
      const action = idx < fetchActions.length ? fetchActions[idx] : fetchActions[fetchActions.length - 1];
      if (action.__throw) {
        throw action.error;
      }
      return action;
    };

    const listForRef = async (params) => {
      const fetchImpl = (params.request && params.request.fetch) || baseFetch;
      try {
        const res = await fetchImpl(
          "https://api.github.com/repos/alliance-genome/agr_ai_curation/commits/deadbeef1234/check-runs"
        );
        if (res && typeof res.json === "function") {
          const data = await res.json();
          return { status: res.status, headers: res.headers || {}, data };
        }
        return res;
      } catch (err) {
        // Mirrors @octokit/request v8 fetchWrapper: converts fetch and body-parse
        // exceptions into synthetic status=500 RequestErrors with no response/cause.
        const synthetic = new Error(err.message || "fetch failed");
        synthetic.status = 500;
        synthetic.request = { method: "GET" };
        throw synthetic;
      }
    };
    listForRef.endpoint = { DEFAULTS: { request: { fetch: baseFetch } } };

    return {
      github: { rest: { checks: { listForRef } } },
      context: {
        repo: { owner: "alliance-genome", repo: "agr_ai_curation" },
        payload: { pull_request: { head: { sha: "deadbeef1234" } } },
      },
      core: {
        info: (msg) => logs.info.push(msg),
        warning: (msg) => logs.warning.push(msg),
        setFailed: (msg) => logs.failed.push(msg),
      },
      env: {
        REQUIRED_CHECKS: "Backend Unit Tests,Frontend Tests",
        CHECK_DISCOVERY_TIMEOUT_SECONDS: "180",
        CHECK_WAIT_TIMEOUT_SECONDS: "7200",
        CHECK_POLL_INTERVAL_SECONDS: "20",
        CHECK_LIST_MAX_RETRIES: "3",
        CHECK_LIST_RETRY_BACKOFF_SECONDS: "5",
        CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS: "30",
      },
      now: () => nowMs,
      sleep: async (ms) => {
        sleeps.push(ms);
        nowMs += ms;
      },
      sleeps,
      logs,
      getCallCount: () => callCount,
    };
  }

  // Permanent TLS certificate failure must NOT be retried even though Octokit wraps it as status=500.
  const tlsHarness = createOctokitBoundaryHarness([
    networkError({
      causeCode: "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
      message: "fetch failed",
    }),
  ]);
  const tlsResult = await waitForRequiredChecks(tlsHarness);
  assert.deepEqual(tlsResult, { ok: false, reason: "api_error" });
  assert.equal(tlsHarness.getCallCount(), 1);
  assert.deepEqual(tlsHarness.sleeps, []);
  assert.equal(tlsHarness.logs.warning.length, 0);
  assert.equal(tlsHarness.logs.failed.length, 1);
  assert.match(tlsHarness.logs.failed[0], /after 1 attempt \(code=UNABLE_TO_VERIFY_LEAF_SIGNATURE\)/);

  // HTTP 409 with malformed/empty JSON body: fetch resolves with status=409, then response.json()
  // throws SyntaxError which Octokit wraps as synthetic status=500. Must fail immediately as 409.
  const bad409JsonHarness = createOctokitBoundaryHarness([
    {
      status: 409,
      headers: { "content-type": "application/json" },
      async json() {
        throw new SyntaxError("Unexpected end of JSON input");
      },
    },
    pageResponse(passingRuns()),
  ]);
  const bad409Result = await waitForRequiredChecks(bad409JsonHarness);
  assert.deepEqual(bad409Result, { ok: false, reason: "api_error" });
  assert.equal(bad409JsonHarness.getCallCount(), 1);
  assert.deepEqual(bad409JsonHarness.sleeps, []);
  assert.equal(bad409JsonHarness.logs.warning.length, 0);
  assert.equal(bad409JsonHarness.logs.failed.length, 1);
  assert.match(bad409JsonHarness.logs.failed[0], /after 1 attempt \(status=409\)/);

  // Transient ECONNRESET wrapped the same way MUST retry and recover.
  const resetHarness = createOctokitBoundaryHarness([
    networkError({ causeCode: "ECONNRESET", message: "fetch failed" }),
    pageResponse(passingRuns()),
  ]);
  const resetResult = await waitForRequiredChecks(resetHarness);
  assert.deepEqual(resetResult, { ok: true, reason: "checks_passed" });
  assert.equal(resetHarness.getCallCount(), 2);
  assert.deepEqual(resetHarness.sleeps, [5000]);
  assert.equal(resetHarness.logs.warning.length, 1);
  assert.match(resetHarness.logs.warning[0], /code=ECONNRESET/);
  assert.equal(resetHarness.logs.failed.length, 0);
});

test("3. fails closed after exhausting CHECK_LIST_MAX_RETRIES on repeated HTTP 500s", async () => {
  const harness = createHarness([httpError(500, "Server Error")], {
    CHECK_LIST_MAX_RETRIES: "3",
    CHECK_LIST_RETRY_BACKOFF_SECONDS: "5",
    CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS: "30",
  });

  const result = await waitForRequiredChecks(harness);

  assert.deepEqual(result, { ok: false, reason: "api_error" });
  assert.equal(harness.getCallCount(), 4);
  assert.deepEqual(harness.sleeps, [5000, 10000, 20000]);
  assert.equal(harness.logs.warning.length, 3);
  assert.equal(harness.logs.failed.length, 1);
  assert.match(
    harness.logs.failed[0],
    /Failed to list check runs for deadbeef1234 after 4 attempts \(status=500\): Server Error/
  );
});

test("4. repeated HTTP 500s during discovery past CHECK_DISCOVERY_TIMEOUT_SECONDS fail closed instead of path-filtering", async () => {
  const harness = createHarness(
    [
      [],
      ({ callIndex }) => {
        if (callIndex === 1) {
          harness.advanceTime(25_000);
        }
        return httpError(500, "GitHub Checks API 500");
      },
      httpError(500, "GitHub Checks API 500"),
      httpError(500, "GitHub Checks API 500"),
      httpError(500, "GitHub Checks API 500"),
    ],
    {
      CHECK_DISCOVERY_TIMEOUT_SECONDS: "20",
      CHECK_POLL_INTERVAL_SECONDS: "10",
      CHECK_LIST_MAX_RETRIES: "3",
      CHECK_LIST_RETRY_BACKOFF_SECONDS: "5",
    }
  );

  const result = await waitForRequiredChecks(harness);

  assert.deepEqual(result, { ok: false, reason: "api_error" });
  assert.equal(harness.getCallCount(), 5);
  assert.equal(harness.logs.failed.length, 1);
  assert.match(harness.logs.failed[0], /Failed to list check runs for deadbeef1234 after 4 attempts/);
  assert.ok(!harness.logs.info.some((line) => line.includes("likely path-filtered")));
});

test("5. fails immediately with zero retries on non-transient HTTP 4xx (including 409) and malformed pages", async () => {
  for (const status of [400, 401, 403, 404, 409, 422]) {
    const err = new Error(`HTTP ${status}`);
    err.status = status;
    err.response = { status };
    // Even if a cause code looks transient, an explicit non-transient HTTP status must fail immediately.
    err.cause = { code: "ECONNRESET" };
    assert.equal(isTransientCheckListError(err), false);

    const harness = createHarness([{ __throw: true, error: err }]);
    const result = await waitForRequiredChecks(harness);

    assert.deepEqual(result, { ok: false, reason: "api_error" });
    assert.equal(harness.getCallCount(), 1);
    assert.deepEqual(harness.sleeps, []);
    assert.equal(harness.logs.warning.length, 0);
    assert.equal(harness.logs.failed.length, 1);
    assert.match(harness.logs.failed[0], new RegExp(`after 1 attempt \\(status=${status}\\)`));
    assert.ok(!harness.logs.info.some((line) => line.includes("likely path-filtered")));
  }

  for (const malformed of [
    { __rawResponse: true, value: null },
    { __rawResponse: true, value: { headers: {}, data: { check_runs: [] } } },
    { __rawResponse: true, value: { status: 200, headers: {}, data: null } },
    { __rawResponse: true, value: { status: 200, headers: {}, data: {} } },
    { __rawResponse: true, value: { status: 200, headers: {}, data: { check_runs: [null] } } },
    { __rawResponse: true, value: { status: 200, headers: {}, data: { check_runs: [{ name: "" }] } } },
    { __rawResponse: true, value: { status: 409, headers: {}, data: { check_runs: [] } } },
  ]) {
    const badHarness = createHarness([malformed], { CHECK_DISCOVERY_TIMEOUT_SECONDS: "0" });
    const badResult = await waitForRequiredChecks(badHarness);
    assert.deepEqual(badResult, { ok: false, reason: "api_error" });
    assert.equal(badHarness.getCallCount(), 1);
    assert.deepEqual(badHarness.sleeps, []);
    assert.equal(badHarness.logs.failed.length, 1);
    assert.ok(!badHarness.logs.info.some((line) => line.includes("likely path-filtered")));
  }
});

test("6. enforces CHECK_WAIT_TIMEOUT_SECONDS budget on retry sleeps, post-recovery poll sleeps, and slow final polls", async () => {
  const retryBudgetHarness = createHarness([httpError(503, "Service Unavailable")], {
    CHECK_WAIT_TIMEOUT_SECONDS: "12",
    CHECK_LIST_MAX_RETRIES: "5",
    CHECK_LIST_RETRY_BACKOFF_SECONDS: "5",
    CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS: "30",
  });
  const startedAt = retryBudgetHarness.getNowMs();

  const retryBudgetResult = await waitForRequiredChecks(retryBudgetHarness);

  // Attempt 1 fails at t=0 (remaining=12s) -> sleeps 5s (t=5s).
  // Attempt 2 fails at t=5s (remaining=7s) -> next backoff is 10s >= 7s -> stops immediately.
  assert.deepEqual(retryBudgetResult, { ok: false, reason: "api_error" });
  assert.equal(retryBudgetHarness.getCallCount(), 2);
  assert.deepEqual(retryBudgetHarness.sleeps, [5000]);
  assert.equal(retryBudgetHarness.getNowMs() - startedAt, 5000);
  assert.equal(retryBudgetHarness.logs.warning.length, 1);
  assert.equal(retryBudgetHarness.logs.failed.length, 1);
  assert.match(retryBudgetHarness.logs.failed[0], /wait budget exhausted with 7s remaining/);

  // Mixed retry + pending poll: 503 at t=20s recovers at t=25s while check is still in_progress.
  // Next poll sleep must be capped at remaining 15s (not 20s) so the check is evaluated at t=40s
  // and times out rather than overshooting to t=45s where it would pass.
  const callTimestamps = [];
  const mixedHarness = createHarness(
    [
      ({ nowMs, params }) => {
        const elapsed = nowMs - mixedStart;
        callTimestamps.push(elapsed);
        if (elapsed < 40_000) {
          assert.ok(params.request && params.request.signal, "expected request AbortSignal while budget remains");
        }
        if (elapsed === 20_000) {
          return httpError(503, "Service Unavailable");
        }
        return [
          {
            name: "Backend Unit Tests",
            status: elapsed >= 45_000 ? "completed" : "in_progress",
            conclusion: elapsed >= 45_000 ? "success" : null,
            started_at: "2026-12-03T12:00:00Z",
          },
        ];
      },
    ],
    {
      REQUIRED_CHECKS: "Backend Unit Tests",
      CHECK_WAIT_TIMEOUT_SECONDS: "40",
      CHECK_POLL_INTERVAL_SECONDS: "20",
      CHECK_LIST_MAX_RETRIES: "3",
      CHECK_LIST_RETRY_BACKOFF_SECONDS: "5",
    }
  );
  const mixedStart = mixedHarness.getNowMs();

  const mixedResult = await waitForRequiredChecks(mixedHarness);

  assert.deepEqual(mixedResult, { ok: false, reason: "timeout" });
  assert.deepEqual(callTimestamps, [0, 20_000, 25_000, 40_000]);
  assert.deepEqual(mixedHarness.sleeps, [20_000, 5_000, 15_000]);
  assert.equal(mixedHarness.getNowMs() - mixedStart, 40_000);
  assert.equal(mixedHarness.logs.failed.length, 1);
  assert.match(mixedHarness.logs.failed[0], /Timed out waiting for Unit Tests checks to finish/);

  // Slow final poll: poll starts at t=40s and takes 5s (returning at t=45s > 40s budget) with
  // completed/success. Must still time out rather than accepting a pass past the wait deadline.
  const slowFinalHarness = createHarness(
    [
      ({ callIndex }) => {
        if (callIndex === 2) {
          slowFinalHarness.advanceTime(5_000);
          return [
            {
              name: "Backend Unit Tests",
              status: "completed",
              conclusion: "success",
              started_at: "2026-12-03T12:00:00Z",
            },
          ];
        }
        return [
          {
            name: "Backend Unit Tests",
            status: "in_progress",
            conclusion: null,
            started_at: "2026-12-03T12:00:00Z",
          },
        ];
      },
    ],
    {
      REQUIRED_CHECKS: "Backend Unit Tests",
      CHECK_WAIT_TIMEOUT_SECONDS: "40",
      CHECK_POLL_INTERVAL_SECONDS: "20",
    }
  );

  const slowFinalResult = await waitForRequiredChecks(slowFinalHarness);

  assert.deepEqual(slowFinalResult, { ok: false, reason: "timeout" });
  assert.equal(slowFinalHarness.getCallCount(), 3);
  assert.equal(slowFinalHarness.logs.failed.length, 1);
  assert.match(slowFinalHarness.logs.failed[0], /wait budget of 40s exceeded at 45s/);
});

test("7. fails required checks normally after recovering from a transient HTTP 500", async () => {
  const harness = createHarness([
    httpError(500, "Internal Server Error"),
    [
      {
        name: "Backend Unit Tests",
        status: "completed",
        conclusion: "success",
        started_at: "2026-12-03T12:00:00Z",
      },
      {
        name: "Frontend Tests",
        status: "completed",
        conclusion: "failure",
        started_at: "2026-12-03T12:00:05Z",
      },
    ],
  ]);

  const result = await waitForRequiredChecks(harness);

  assert.deepEqual(result, { ok: false, reason: "checks_failed" });
  assert.equal(harness.getCallCount(), 2);
  assert.deepEqual(harness.sleeps, [5000]);
  assert.equal(harness.logs.warning.length, 1);
  assert.deepEqual(harness.logs.failed, [
    "Required Unit Tests checks failed: Frontend Tests=failure",
  ]);
});

test("8. legitimately empty check list still passes as path-filtered after CHECK_DISCOVERY_TIMEOUT_SECONDS", async () => {
  const harness = createHarness([[]], {
    CHECK_DISCOVERY_TIMEOUT_SECONDS: "40",
    CHECK_POLL_INTERVAL_SECONDS: "20",
  });

  const result = await waitForRequiredChecks(harness);

  assert.deepEqual(result, { ok: true, reason: "path_filtered" });
  assert.equal(harness.getCallCount(), 3);
  assert.deepEqual(harness.sleeps, [20000, 20000]);
  assert.equal(harness.logs.failed.length, 0);
  assert.ok(harness.logs.info.some((line) => line.includes("likely path-filtered")));
});

test("9. CHECK_LIST_MAX_RETRIES='0' disables retries and invalid env config throws fail-closed", async () => {
  const zeroRetryHarness = createHarness([httpError(500, "Server Error")], {
    CHECK_LIST_MAX_RETRIES: "0",
  });

  const result = await waitForRequiredChecks(zeroRetryHarness);

  assert.deepEqual(result, { ok: false, reason: "api_error" });
  assert.equal(zeroRetryHarness.getCallCount(), 1);
  assert.deepEqual(zeroRetryHarness.sleeps, []);
  assert.equal(zeroRetryHarness.logs.warning.length, 0);
  assert.equal(zeroRetryHarness.logs.failed.length, 1);
  assert.match(zeroRetryHarness.logs.failed[0], /after 1 attempt \(status=500\)/);

  const invalidEnvCases = [
    { CHECK_LIST_MAX_RETRIES: "-1" },
    { CHECK_LIST_MAX_RETRIES: "1.5" },
    { CHECK_LIST_MAX_RETRIES: "NaN" },
    { CHECK_LIST_MAX_RETRIES: "" },
    { CHECK_LIST_MAX_RETRIES: "abc" },
    { CHECK_LIST_RETRY_BACKOFF_SECONDS: "0" },
    { CHECK_LIST_RETRY_BACKOFF_SECONDS: "-5" },
    { CHECK_LIST_RETRY_BACKOFF_SECONDS: "NaN" },
    { CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS: "0" },
    { CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS: "-1" },
    { CHECK_WAIT_TIMEOUT_SECONDS: "0" },
    { CHECK_POLL_INTERVAL_SECONDS: "-10" },
    { CHECK_DISCOVERY_TIMEOUT_SECONDS: "-1" },
  ];

  for (const badEnv of invalidEnvCases) {
    const badHarness = createHarness([passingRuns()], badEnv);
    await assert.rejects(
      () => waitForRequiredChecks(badHarness),
      /Invalid CHECK_/,
      `Expected invalid env ${JSON.stringify(badEnv)} to throw`
    );
  }
});

test("paginates multi-page check-run responses via Link rel=next, follows empty pages with rel=next, and fails on pagination loops", async () => {
  const retryHarness = createHarness([
    pageResponse(
      [
        {
          name: "Backend Unit Tests",
          status: "completed",
          conclusion: "success",
          started_at: "2026-12-03T12:00:00Z",
        },
      ],
      {
        headers: {
          link: '<https://api.github.com/repos/alliance-genome/agr_ai_curation/commits/deadbeef1234/check-runs?per_page=100&page=2>; rel="next"',
        },
      }
    ),
    httpError(503, "Service Unavailable on page 2"),
    pageResponse(
      [
        {
          name: "Backend Unit Tests",
          status: "completed",
          conclusion: "success",
          started_at: "2026-12-03T12:00:00Z",
        },
      ],
      {
        headers: {
          link: '<https://api.github.com/repos/alliance-genome/agr_ai_curation/commits/deadbeef1234/check-runs?per_page=100&page=2>; rel="next"',
        },
      }
    ),
    pageResponse(
      [
        {
          name: "Frontend Tests",
          status: "completed",
          conclusion: "success",
          started_at: "2026-12-03T12:00:05Z",
        },
      ],
      {
        headers: {
          link: '<https://api.github.com/repos/alliance-genome/agr_ai_curation/commits/deadbeef1234/check-runs?per_page=100&page=1>; rel="prev"',
        },
      }
    ),
  ]);

  const retryResult = await waitForRequiredChecks(retryHarness);
  assert.deepEqual(retryResult, { ok: true, reason: "checks_passed" });
  assert.deepEqual(retryHarness.pagesRequested, [1, 2, 1, 2]);
  assert.deepEqual(retryHarness.sleeps, [5000]);
  assert.equal(retryHarness.logs.warning.length, 1);
  assert.equal(retryHarness.logs.failed.length, 0);

  // An empty first page advertising rel="next" MUST follow page 2 instead of returning path_filtered.
  const emptyFirstPageHarness = createHarness(
    [
      pageResponse([], {
        totalCount: 1,
        headers: {
          link: '<https://api.github.com/repos/alliance-genome/agr_ai_curation/commits/deadbeef1234/check-runs?per_page=100&page=2>; rel="next"',
        },
      }),
      pageResponse([
        {
          name: "Backend Unit Tests",
          status: "completed",
          conclusion: "failure",
          started_at: "2026-12-03T12:00:00Z",
        },
      ]),
    ],
    {
      REQUIRED_CHECKS: "Backend Unit Tests",
      CHECK_DISCOVERY_TIMEOUT_SECONDS: "0",
    }
  );

  const emptyFirstResult = await waitForRequiredChecks(emptyFirstPageHarness);
  assert.deepEqual(emptyFirstResult, { ok: false, reason: "checks_failed" });
  assert.deepEqual(emptyFirstPageHarness.pagesRequested, [1, 2]);
  assert.deepEqual(emptyFirstPageHarness.logs.failed, [
    "Required Unit Tests checks failed: Backend Unit Tests=failure",
  ]);

  // A rel="next" loop pointing back to an already-visited page must fail closed.
  const loopHarness = createHarness(
    [
      pageResponse([], {
        totalCount: 1,
        headers: {
          link: '<https://api.github.com/repos/alliance-genome/agr_ai_curation/commits/deadbeef1234/check-runs?per_page=100&page=1>; rel="next"',
        },
      }),
    ],
    { CHECK_DISCOVERY_TIMEOUT_SECONDS: "0" }
  );
  const loopResult = await waitForRequiredChecks(loopHarness);
  assert.deepEqual(loopResult, { ok: false, reason: "api_error" });
  assert.equal(loopHarness.logs.failed.length, 1);
  assert.match(loopHarness.logs.failed[0], /Pagination loop detected/);
});

test("preserves latest-run selection by started_at/created_at and pending wait-timeout behavior", async () => {
  const latestRunHarness = createHarness([
    [
      {
        name: "Backend Unit Tests",
        status: "completed",
        conclusion: "failure",
        started_at: "2026-12-03T12:00:00Z",
      },
      {
        name: "Backend Unit Tests",
        status: "completed",
        conclusion: "success",
        created_at: "2026-12-03T12:05:00Z",
      },
      {
        name: "Frontend Tests",
        status: "completed",
        conclusion: "neutral",
        started_at: "2026-12-03T12:01:00Z",
      },
    ],
  ]);

  const latestResult = await waitForRequiredChecks(latestRunHarness);
  assert.deepEqual(latestResult, { ok: true, reason: "checks_passed" });
  assert.equal(latestRunHarness.logs.failed.length, 0);

  const timeoutHarness = createHarness(
    [
      [
        {
          name: "Backend Unit Tests",
          status: "in_progress",
          conclusion: null,
          started_at: "2026-12-03T12:00:00Z",
        },
      ],
    ],
    {
      CHECK_WAIT_TIMEOUT_SECONDS: "40",
      CHECK_POLL_INTERVAL_SECONDS: "20",
    }
  );

  const timeoutResult = await waitForRequiredChecks(timeoutHarness);
  assert.deepEqual(timeoutResult, { ok: false, reason: "timeout" });
  assert.equal(timeoutHarness.logs.failed.length, 1);
  assert.match(
    timeoutHarness.logs.failed[0],
    /Timed out waiting for Unit Tests checks to finish\. Missing: Frontend Tests\. Pending: Backend Unit Tests\./
  );
});

test("listCheckRunsWithRetry rejects directly on frozen error objects and invalid options", async () => {
  const frozenErr = Object.freeze(Object.assign(new Error("Frozen 500"), { status: 500 }));
  const harness = createHarness([{ __throw: true, error: frozenErr }]);

  await assert.rejects(
    () =>
      listCheckRunsWithRetry({
        github: harness.github,
        owner: "alliance-genome",
        repo: "agr_ai_curation",
        ref: "deadbeef1234",
        core: harness.core,
        maxRetries: 1,
        retryBackoffMs: 1000,
        retryMaxBackoffMs: 5000,
        deadlineMs: harness.getNowMs() + 10_000,
        now: harness.now,
        sleep: harness.sleep,
      }),
    (err) => err === frozenErr
  );
  assert.equal(harness.getCallCount(), 2);
  assert.deepEqual(harness.sleeps, [1000]);

  await assert.rejects(
    () =>
      listCheckRunsWithRetry({
        github: harness.github,
        owner: "alliance-genome",
        repo: "agr_ai_curation",
        ref: "deadbeef1234",
        core: harness.core,
        maxRetries: -1,
      }),
    /Invalid maxRetries/
  );
});
