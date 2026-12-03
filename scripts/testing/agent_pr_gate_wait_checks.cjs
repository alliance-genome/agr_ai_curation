"use strict";

const DEFAULT_CHECK_DISCOVERY_TIMEOUT_SECONDS = 180;
const DEFAULT_CHECK_WAIT_TIMEOUT_SECONDS = 7200;
const DEFAULT_CHECK_POLL_INTERVAL_SECONDS = 20;
const DEFAULT_CHECK_LIST_MAX_RETRIES = 3;
const DEFAULT_CHECK_LIST_RETRY_BACKOFF_SECONDS = 5;
const DEFAULT_CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS = 30;
const CHECK_RUNS_PER_PAGE = 100;
const MAX_NODE_TIMEOUT_MS = 2_147_483_647;

const TRANSIENT_HTTP_STATUSES = new Set([500, 502, 503, 504]);
const TRANSIENT_NETWORK_ERROR_CODES = new Set([
  "ECONNRESET",
  "ETIMEDOUT",
  "EAI_AGAIN",
  "ENOTFOUND",
  "ECONNREFUSED",
  "EPIPE",
  "ESOCKETTIMEDOUT",
  "UND_ERR_CONNECT_TIMEOUT",
  "UND_ERR_HEADERS_TIMEOUT",
  "UND_ERR_BODY_TIMEOUT",
  "UND_ERR_SOCKET",
  "UND_ERR_CLOSED",
]);

const CHECK_LIST_ERROR_META = new WeakMap();

const defaultSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function parseIntegerEnv(env, name, defaultValue, { min = 0 } = {}) {
  const raw = env[name];
  if (raw === undefined) {
    return defaultValue;
  }
  const trimmed = typeof raw === "string" ? raw.trim() : String(raw).trim();
  if (!/^-?\d+$/.test(trimmed)) {
    throw new Error(`Invalid ${name}=${JSON.stringify(raw)}: expected an integer >= ${min}`);
  }
  const parsed = Number(trimmed);
  if (!Number.isSafeInteger(parsed) || parsed < min) {
    throw new Error(`Invalid ${name}=${JSON.stringify(raw)}: expected an integer >= ${min}`);
  }
  return parsed;
}

function parseNumberEnv(env, name, defaultValue, { min = 0, allowZero = true } = {}) {
  const raw = env[name];
  if (raw === undefined) {
    return defaultValue;
  }
  const trimmed = typeof raw === "string" ? raw.trim() : String(raw).trim();
  if (trimmed === "") {
    throw new Error(`Invalid ${name}=${JSON.stringify(raw)}: expected a finite number`);
  }
  const parsed = Number(trimmed);
  const tooSmall = allowZero ? parsed < min : parsed <= min;
  if (!Number.isFinite(parsed) || tooSmall) {
    const comparator = allowZero ? `>= ${min}` : `> ${min}`;
    throw new Error(`Invalid ${name}=${JSON.stringify(raw)}: expected a finite number ${comparator}`);
  }
  return parsed;
}

function extractHttpStatus(err) {
  if (!err || typeof err !== "object") {
    return undefined;
  }
  const raw =
    err.status !== undefined && err.status !== null
      ? err.status
      : err.response && err.response.status;
  if (typeof raw === "number" && Number.isInteger(raw)) {
    return raw;
  }
  if (typeof raw === "string" && /^\d+$/.test(raw.trim())) {
    return Number(raw.trim());
  }
  return undefined;
}

function extractErrorCodes(err) {
  const codes = [];
  if (!err || typeof err !== "object") {
    return codes;
  }
  if (typeof err.code === "string" && err.code.trim() !== "") {
    codes.push(err.code.trim());
  }
  if (
    err.cause &&
    typeof err.cause === "object" &&
    typeof err.cause.code === "string" &&
    err.cause.code.trim() !== ""
  ) {
    const causeCode = err.cause.code.trim();
    if (!codes.includes(causeCode)) {
      codes.push(causeCode);
    }
  }
  return codes;
}

function isTransientCheckListError(err) {
  if (!err || typeof err !== "object") {
    return false;
  }
  const status = extractHttpStatus(err);
  if (status !== undefined) {
    return TRANSIENT_HTTP_STATUSES.has(status);
  }
  const codes = extractErrorCodes(err);
  return codes.some((code) => TRANSIENT_NETWORK_ERROR_CODES.has(code));
}

function describeErrorDetail(err) {
  const status = extractHttpStatus(err);
  if (status !== undefined) {
    return `status=${status}`;
  }
  const codes = extractErrorCodes(err);
  if (codes.length > 0) {
    const transientCode = codes.find((code) => TRANSIENT_NETWORK_ERROR_CODES.has(code));
    return `code=${transientCode || codes[0]}`;
  }
  if (err && typeof err === "object" && typeof err.name === "string" && err.name.trim() !== "") {
    return `error=${err.name.trim()}`;
  }
  return `error=${typeof err}`;
}

function formatSeconds(ms) {
  const seconds = ms / 1000;
  return Number.isInteger(seconds) ? `${seconds}s` : `${Number(seconds.toFixed(2))}s`;
}

function toThrowableError(err) {
  if (err && typeof err === "object") {
    return err;
  }
  return new Error(String(err));
}

function formatCheckListFailure(err, ref) {
  const meta = err && typeof err === "object" ? CHECK_LIST_ERROR_META.get(err) : undefined;
  const attempts = meta ? meta.attempts : 1;
  const attemptLabel = attempts === 1 ? "1 attempt" : `${attempts} attempts`;
  const detail = describeErrorDetail(err);
  const message =
    err && typeof err === "object" && typeof err.message === "string" && err.message.trim() !== ""
      ? err.message.trim()
      : String(err);

  if (meta && meta.budgetExhausted) {
    const remaining = Math.max(0, Math.floor((meta.remainingMs || 0) / 1000));
    return `Failed to list check runs for ${ref} after ${attemptLabel} (${detail}, wait budget exhausted with ${remaining}s remaining): ${message}`;
  }

  return `Failed to list check runs for ${ref} after ${attemptLabel} (${detail}): ${message}`;
}

function hasLinkHeader(headers) {
  if (!headers || typeof headers !== "object") {
    return false;
  }
  const linkHeader = headers.link || headers.Link;
  return typeof linkHeader === "string" && linkHeader.trim() !== "";
}

function extractNextPageNumber(headers) {
  if (!headers || typeof headers !== "object") {
    return undefined;
  }
  const linkHeader = headers.link || headers.Link;
  if (typeof linkHeader !== "string") {
    return undefined;
  }
  const match = linkHeader.match(/<([^>]+)>;\s*rel="next"/i);
  if (!match) {
    return undefined;
  }
  try {
    const parsedUrl = new URL(match[1]);
    const pageParam = parsedUrl.searchParams.get("page");
    if (pageParam && /^\d+$/.test(pageParam)) {
      const pageNum = Number(pageParam);
      if (Number.isSafeInteger(pageNum) && pageNum > 0) {
        return pageNum;
      }
    }
  } catch {
    // Relative or synthetic Link URL: caller falls back to page + 1.
  }
  return null;
}

function resolveBaseFetch(github) {
  const candidates = [
    github &&
      github.rest &&
      github.rest.checks &&
      github.rest.checks.listForRef &&
      github.rest.checks.listForRef.endpoint &&
      github.rest.checks.listForRef.endpoint.DEFAULTS &&
      github.rest.checks.listForRef.endpoint.DEFAULTS.request &&
      github.rest.checks.listForRef.endpoint.DEFAULTS.request.fetch,
    github &&
      github.request &&
      github.request.endpoint &&
      github.request.endpoint.DEFAULTS &&
      github.request.endpoint.DEFAULTS.request &&
      github.request.endpoint.DEFAULTS.request.fetch,
    typeof globalThis.fetch === "function" ? globalThis.fetch : undefined,
  ];
  return candidates.find((fn) => typeof fn === "function");
}

async function fetchCheckRunsPage({ github, owner, repo, ref, page, deadlineMs, now }) {
  const baseFetch = resolveBaseFetch(github);
  let transportError;
  let observedHttpStatus;
  const params = {
    owner,
    repo,
    ref,
    per_page: CHECK_RUNS_PER_PAGE,
    page,
  };

  const requestOpts = {};
  let abortTimer;

  if (Number.isFinite(deadlineMs) && typeof AbortController === "function") {
    const remainingMs = deadlineMs - now();
    if (remainingMs > 0) {
      const controller = new AbortController();
      requestOpts.signal = controller.signal;
      abortTimer = setTimeout(() => {
        const timeoutErr = new Error(
          `Timed out listing check runs for ${ref} (page ${page}): wait budget exhausted`
        );
        timeoutErr.name = "AbortError";
        controller.abort(timeoutErr);
      }, Math.min(remainingMs, MAX_NODE_TIMEOUT_MS));
      if (typeof abortTimer.unref === "function") {
        abortTimer.unref();
      }
    }
  }

  // Preserve both low-level fetch transport errors and received HTTP statuses
  // before Octokit's request wrapper converts fetch or body-parse exceptions
  // into synthetic status=500 RequestErrors without err.response or err.cause.
  if (baseFetch) {
    requestOpts.fetch = async (...fetchArgs) => {
      try {
        const fetchResponse = await baseFetch(...fetchArgs);
        if (
          fetchResponse &&
          typeof fetchResponse === "object" &&
          typeof fetchResponse.status === "number" &&
          Number.isInteger(fetchResponse.status)
        ) {
          observedHttpStatus = fetchResponse.status;
        }
        return fetchResponse;
      } catch (err) {
        transportError = err;
        throw err;
      }
    };
  }

  if (Object.keys(requestOpts).length > 0) {
    params.request = requestOpts;
  }

  let response;
  try {
    response = await github.rest.checks.listForRef(params);
  } catch (err) {
    const hasHttpResponse = Boolean(err && typeof err === "object" && err.response);
    if (transportError && !hasHttpResponse) {
      throw transportError;
    }
    if (observedHttpStatus !== undefined && !hasHttpResponse) {
      const statusErr = new Error(
        (err && typeof err === "object" && typeof err.message === "string" && err.message) ||
          `HTTP ${observedHttpStatus} from checks.listForRef for ${ref} (page ${page})`
      );
      statusErr.status = observedHttpStatus;
      statusErr.response = { status: observedHttpStatus };
      statusErr.cause = err;
      throw statusErr;
    }
    throw err;
  } finally {
    if (abortTimer !== undefined) {
      clearTimeout(abortTimer);
    }
  }

  if (!response || typeof response !== "object") {
    throw new Error(
      `Expected response object from checks.listForRef for ${ref} (page ${page}), got ${
        response === null ? "null" : typeof response
      }`
    );
  }

  if (typeof response.status !== "number" || !Number.isInteger(response.status)) {
    throw new Error(
      `Expected numeric HTTP status from checks.listForRef for ${ref} (page ${page}), got ${JSON.stringify(
        response.status
      )}`
    );
  }

  if (response.status < 200 || response.status >= 300) {
    const httpErr = new Error(
      `Unexpected HTTP status ${response.status} from checks.listForRef for ${ref} (page ${page})`
    );
    httpErr.status = response.status;
    httpErr.response = response;
    throw httpErr;
  }

  const data = response.data;
  if (!data || typeof data !== "object" || !Array.isArray(data.check_runs)) {
    throw new Error(
      `Expected response.data.check_runs array from checks.listForRef for ${ref} (page ${page}), got ${
        data === null ? "null" : typeof data
      }`
    );
  }

  for (const run of data.check_runs) {
    if (!run || typeof run !== "object" || typeof run.name !== "string" || run.name.trim() === "") {
      throw new Error(
        `Expected check run objects with non-empty string names from checks.listForRef for ${ref} (page ${page})`
      );
    }
  }

  return response;
}

async function fetchAllCheckRuns({ github, owner, repo, ref, deadlineMs, now }) {
  const allRuns = [];
  const visitedPages = new Set();
  let page = 1;

  // Paginate checks.listForRef directly rather than via github.paginate so HTTP
  // 409 responses and null response bodies are never normalized into [].
  while (true) {
    visitedPages.add(page);
    const response = await fetchCheckRunsPage({ github, owner, repo, ref, page, deadlineMs, now });
    const pageRuns = response.data.check_runs;
    allRuns.push(...pageRuns);

    const nextPageFromLink = extractNextPageNumber(response.headers);
    if (nextPageFromLink !== undefined) {
      const nextPage = nextPageFromLink !== null ? nextPageFromLink : page + 1;
      if (visitedPages.has(nextPage)) {
        throw new Error(
          `Pagination loop detected while listing check runs for ${ref} at page ${nextPage}`
        );
      }
      page = nextPage;
      continue;
    }

    if (
      !hasLinkHeader(response.headers) &&
      typeof response.data.total_count === "number" &&
      allRuns.length < response.data.total_count
    ) {
      if (pageRuns.length === 0) {
        throw new Error(
          `Incomplete check runs listing for ${ref}: received ${allRuns.length} of ${response.data.total_count} runs before empty page ${page}`
        );
      }
      page += 1;
      continue;
    }

    return allRuns;
  }
}

async function listCheckRunsWithRetry({
  github,
  owner,
  repo,
  ref,
  core,
  maxRetries = DEFAULT_CHECK_LIST_MAX_RETRIES,
  retryBackoffMs = DEFAULT_CHECK_LIST_RETRY_BACKOFF_SECONDS * 1000,
  retryMaxBackoffMs = DEFAULT_CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS * 1000,
  deadlineMs = Infinity,
  now = () => Date.now(),
  sleep = defaultSleep,
}) {
  if (!Number.isSafeInteger(maxRetries) || maxRetries < 0) {
    throw new Error(`Invalid maxRetries=${JSON.stringify(maxRetries)}: expected an integer >= 0`);
  }
  if (typeof retryBackoffMs !== "number" || !Number.isFinite(retryBackoffMs) || retryBackoffMs <= 0) {
    throw new Error(
      `Invalid retryBackoffMs=${JSON.stringify(retryBackoffMs)}: expected a finite number > 0`
    );
  }
  if (
    typeof retryMaxBackoffMs !== "number" ||
    !Number.isFinite(retryMaxBackoffMs) ||
    retryMaxBackoffMs <= 0
  ) {
    throw new Error(
      `Invalid retryMaxBackoffMs=${JSON.stringify(retryMaxBackoffMs)}: expected a finite number > 0`
    );
  }
  if (typeof deadlineMs !== "number" || Number.isNaN(deadlineMs)) {
    throw new Error(`Invalid deadlineMs=${JSON.stringify(deadlineMs)}: expected a number`);
  }

  const maxAttempts = maxRetries + 1;

  for (let attempt = 0; ; attempt += 1) {
    try {
      return await fetchAllCheckRuns({ github, owner, repo, ref, deadlineMs, now });
    } catch (rawErr) {
      const err = toThrowableError(rawErr);
      const attempts = attempt + 1;
      const transient = isTransientCheckListError(err);

      if (!transient || attempt >= maxRetries) {
        CHECK_LIST_ERROR_META.set(err, {
          attempts,
          maxAttempts,
          transient,
          budgetExhausted: false,
        });
        throw err;
      }

      const delayMs = Math.min(retryBackoffMs * 2 ** attempt, retryMaxBackoffMs);
      const remainingMs = deadlineMs - now();
      if (remainingMs <= 0 || delayMs >= remainingMs) {
        CHECK_LIST_ERROR_META.set(err, {
          attempts,
          maxAttempts,
          transient: true,
          budgetExhausted: true,
          remainingMs,
          delayMs,
        });
        throw err;
      }

      if (core && typeof core.warning === "function") {
        const remainingLabel = Number.isFinite(remainingMs)
          ? `${Math.max(0, Math.floor(remainingMs / 1000))}s`
          : "unbounded";
        core.warning(
          `Transient error listing check runs for ${ref} (attempt ${attempts}/${maxAttempts}, ${describeErrorDetail(
            err
          )}): retrying in ${formatSeconds(delayMs)} (remaining wait budget: ${remainingLabel}).`
        );
      }

      await sleep(delayMs);
    }
  }
}

async function waitForRequiredChecks({
  github,
  context,
  core,
  env = process.env,
  now = () => Date.now(),
  sleep = defaultSleep,
}) {
  const owner = context && context.repo && context.repo.owner;
  const repo = context && context.repo && context.repo.repo;
  const ref =
    context &&
    context.payload &&
    context.payload.pull_request &&
    context.payload.pull_request.head &&
    context.payload.pull_request.head.sha;

  if (!owner || !repo || !ref) {
    throw new Error("Missing pull request repository or head SHA in GitHub Actions context");
  }

  const requiredChecks = (env.REQUIRED_CHECKS || "")
    .split(",")
    .map((name) => name.trim())
    .filter(Boolean);

  const discoveryTimeoutMs =
    parseNumberEnv(env, "CHECK_DISCOVERY_TIMEOUT_SECONDS", DEFAULT_CHECK_DISCOVERY_TIMEOUT_SECONDS, {
      min: 0,
      allowZero: true,
    }) * 1000;
  const waitTimeoutMs =
    parseNumberEnv(env, "CHECK_WAIT_TIMEOUT_SECONDS", DEFAULT_CHECK_WAIT_TIMEOUT_SECONDS, {
      min: 0,
      allowZero: false,
    }) * 1000;
  const pollIntervalMs =
    parseNumberEnv(env, "CHECK_POLL_INTERVAL_SECONDS", DEFAULT_CHECK_POLL_INTERVAL_SECONDS, {
      min: 0,
      allowZero: false,
    }) * 1000;
  const maxRetries = parseIntegerEnv(env, "CHECK_LIST_MAX_RETRIES", DEFAULT_CHECK_LIST_MAX_RETRIES, {
    min: 0,
  });
  const retryBackoffMs =
    parseNumberEnv(
      env,
      "CHECK_LIST_RETRY_BACKOFF_SECONDS",
      DEFAULT_CHECK_LIST_RETRY_BACKOFF_SECONDS,
      { min: 0, allowZero: false }
    ) * 1000;
  const retryMaxBackoffMs =
    parseNumberEnv(
      env,
      "CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS",
      DEFAULT_CHECK_LIST_RETRY_MAX_BACKOFF_SECONDS,
      { min: 0, allowZero: false }
    ) * 1000;

  const startedAt = now();
  const deadlineMs = startedAt + waitTimeoutMs;

  if (requiredChecks.length === 0) {
    core.info("No REQUIRED_CHECKS configured; skipping wait.");
    return { ok: true, reason: "no_required_checks" };
  }

  const requiredSet = new Set(requiredChecks);
  const isPassingConclusion = (conclusion) =>
    ["success", "neutral", "skipped"].includes((conclusion || "").toLowerCase());

  const pickLatestByName = (runs) => {
    const latest = new Map();
    for (const run of runs) {
      if (!requiredSet.has(run.name)) continue;
      const prior = latest.get(run.name);
      const runTime = Date.parse(run.started_at || run.created_at || 0) || 0;
      const priorTime = prior ? Date.parse(prior.started_at || prior.created_at || 0) || 0 : -1;
      if (!prior || runTime >= priorTime) latest.set(run.name, run);
    }
    return latest;
  };

  while (true) {
    let allRuns;
    try {
      allRuns = await listCheckRunsWithRetry({
        github,
        owner,
        repo,
        ref,
        core,
        maxRetries,
        retryBackoffMs,
        retryMaxBackoffMs,
        deadlineMs,
        now,
        sleep,
      });
    } catch (err) {
      core.setFailed(formatCheckListFailure(err, ref));
      return { ok: false, reason: "api_error" };
    }

    const currentNowMs = now();
    const elapsedMs = currentNowMs - startedAt;
    const remainingWaitMs = deadlineMs - currentNowMs;

    if (elapsedMs > waitTimeoutMs) {
      core.setFailed(
        `Timed out waiting for Unit Tests checks to finish (wait budget of ${Math.floor(
          waitTimeoutMs / 1000
        )}s exceeded at ${Math.floor(elapsedMs / 1000)}s).`
      );
      return { ok: false, reason: "timeout" };
    }

    const latestByName = pickLatestByName(allRuns);
    const discovered = requiredChecks.filter((name) => latestByName.has(name));
    const discoveredCount = discovered.length;

    if (discoveredCount === 0) {
      if (elapsedMs >= discoveryTimeoutMs) {
        core.info(
          `No required Unit Tests checks detected for ${ref} after ${Math.floor(
            discoveryTimeoutMs / 1000
          )}s (likely path-filtered); continuing.`
        );
        return { ok: true, reason: "path_filtered" };
      }

      if (remainingWaitMs <= 0) {
        core.setFailed(
          `Timed out waiting for Unit Tests checks to appear for ${ref} before discovery window completed.`
        );
        return { ok: false, reason: "timeout" };
      }

      core.info(
        `Waiting for Unit Tests checks to appear for ${ref}... (${Math.floor(
          elapsedMs / 1000
        )}s elapsed)`
      );
      await sleep(Math.min(pollIntervalMs, remainingWaitMs));
      continue;
    }

    const missing = requiredChecks.filter((name) => !latestByName.has(name));
    const pending = [];
    const failed = [];

    for (const name of requiredChecks) {
      const run = latestByName.get(name);
      if (!run) continue;

      if (run.status !== "completed") {
        pending.push(name);
        continue;
      }

      if (!isPassingConclusion(run.conclusion)) {
        failed.push(`${name}=${run.conclusion || "unknown"}`);
      }
    }

    core.info(
      `Unit Tests status for ${ref}: discovered=${discoveredCount}/${requiredChecks.length}, pending=${pending.length}, failed=${failed.length}`
    );

    if (missing.length === 0 && pending.length === 0) {
      if (failed.length > 0) {
        core.setFailed(`Required Unit Tests checks failed: ${failed.join(", ")}`);
        return { ok: false, reason: "checks_failed" };
      }
      core.info("All required Unit Tests checks completed successfully.");
      return { ok: true, reason: "checks_passed" };
    }

    if (elapsedMs >= waitTimeoutMs || remainingWaitMs <= 0) {
      core.setFailed(
        `Timed out waiting for Unit Tests checks to finish. Missing: ${
          missing.length ? missing.join(", ") : "none"
        }. Pending: ${pending.length ? pending.join(", ") : "none"}.`
      );
      return { ok: false, reason: "timeout" };
    }

    await sleep(Math.min(pollIntervalMs, remainingWaitMs));
  }
}

module.exports = {
  isTransientCheckListError,
  listCheckRunsWithRetry,
  waitForRequiredChecks,
};
