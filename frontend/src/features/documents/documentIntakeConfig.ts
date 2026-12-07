import { getEnvVar } from '@/utils/env';

const positiveEnvInt = (name: string, fallback: number): number => {
  const rawValue = getEnvVar(name);
  if (rawValue === undefined) {
    return fallback;
  }
  if (!/^\d+$/.test(rawValue) || Number(rawValue) <= 0) {
    throw new Error(`${name} must be a positive integer.`);
  }
  return Number(rawValue);
};

export const PDF_UPLOAD_MAX_SELECTED_FILES = positiveEnvInt(
  'VITE_PDF_UPLOAD_MAX_SELECTED_FILES',
  10,
);

export const PDF_JOB_WINDOW_DAYS = positiveEnvInt('VITE_PDF_JOB_WINDOW_DAYS', 7);

export const PDF_JOB_LIMIT = positiveEnvInt('VITE_PDF_JOB_LIMIT', 50);

export const PDF_JOB_FALLBACK_POLL_INTERVAL_MS = positiveEnvInt(
  'VITE_PDF_JOB_FALLBACK_POLL_INTERVAL_MS',
  5000,
);

export const PDF_PROGRESS_CONNECT_TIMEOUT_MS = positiveEnvInt('VITE_PDF_PROGRESS_CONNECT_TIMEOUT_MS', 5000);
export const PDF_PROGRESS_TIMEOUT_MS = positiveEnvInt('VITE_PDF_PROGRESS_TIMEOUT_MS', 9000000);
export const PDF_PROGRESS_POLL_INTERVAL_MS = positiveEnvInt('VITE_PDF_PROGRESS_POLL_INTERVAL_MS', 1000);
export const getSupplementResumeRetryInitialMs = (): number =>
  positiveEnvInt('VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS', 15000);

export const getSupplementResumeRetryMaxMs = (): number =>
  positiveEnvInt('VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS', 300000);

export const getSupplementResumeLeaseMs = (): number =>
  positiveEnvInt('VITE_SUPPLEMENT_RESUME_LEASE_MS', 15000);

export const getSupplementResumeTimeoutMs = (): number =>
  positiveEnvInt('VITE_GLOBAL_POLL_TIMEOUT_MS', 15000);

export const PAPER_FILES_PENDING_POLL_INTERVAL_MS = positiveEnvInt(
  'VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS',
  15000,
);
