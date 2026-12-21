import { getEnvVar } from '@/utils/env';
import { safeGetItem, safeRemoveItem, safeSetItem } from './browserStorage';

function returnPathLimit(key: string, defaultValue: number): number {
  const raw = getEnvVar(key);
  if (raw === undefined) {
    return defaultValue;
  }
  const limit = Number(raw);
  if (!/^\d+$/.test(raw) || !Number.isSafeInteger(limit) || limit < 1) {
    throw new Error(`${key} must be a positive integer.`);
  }
  return limit;
}

export const INTENDED_PATH_STORAGE_KEY = 'intendedPath';
export const MAX_COOKIE_RETURN_PATH_LENGTH = returnPathLimit('VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS', 2048);
// Same-tab storage can preserve deep links too long for an HTTP cookie.
export const MAX_SESSION_RETURN_PATH_LENGTH = returnPathLimit('VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS', 16384);
const SYNTHETIC_ORIGIN = 'https://return-path.invalid';

const hasControlOrNonAsciiChars = (value: string): boolean => {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code < 0x20 || code >= 0x7f) {
      return true;
    }
  }
  return false;
};

const hasControlChars = (value: string): boolean => {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code < 0x20 || code === 0x7f) {
      return true;
    }
  }
  return false;
};

const hasDotSegments = (pathname: string): boolean => (
  pathname.split('/').some((segment) => segment === '.' || segment === '..')
);

const isAuthApiPath = (pathname: string): boolean => {
  const lowered = pathname.toLowerCase();
  return lowered === '/api/auth' || lowered.startsWith('/api/auth/');
};

const safeDecodePath = (pathname: string): string | null => {
  try {
    return decodeURIComponent(pathname);
  } catch {
    return null;
  }
};

export interface SanitizeReturnPathOptions {
  maxLength?: number;
}

/**
 * Validate a same-origin relative post-login return path.
 *
 * Rejects absolute URLs, protocol-relative URLs, non-ASCII/control characters,
 * backslashes, dot-segments, double slashes, and `/api/auth` callback/login
 * loops. Returns the validated relative path or `null` when invalid.
 */
export function sanitizeReturnPath(
  raw: string | null | undefined,
  options?: SanitizeReturnPathOptions,
): string | null {
  const maxLength = options?.maxLength ?? MAX_SESSION_RETURN_PATH_LENGTH;
  if (typeof raw !== 'string' || raw.length === 0 || raw.length > maxLength) {
    return null;
  }
  if (raw !== raw.trim()) {
    return null;
  }
  if (raw.includes('\\') || hasControlOrNonAsciiChars(raw)) {
    return null;
  }
  if (!raw.startsWith('/') || raw.startsWith('//')) {
    return null;
  }

  // Inspect raw path before URL normalization resolves `.` / `..` segments.
  const rawPathEnd = raw.search(/[?#]/);
  const rawPathname = rawPathEnd === -1 ? raw : raw.slice(0, rawPathEnd);
  if (!rawPathname.startsWith('/') || rawPathname.includes('//') || hasDotSegments(rawPathname)) {
    return null;
  }

  let parsed: URL;
  try {
    parsed = new URL(raw, SYNTHETIC_ORIGIN);
  } catch {
    return null;
  }

  if (parsed.origin !== SYNTHETIC_ORIGIN) {
    return null;
  }
  if (!parsed.pathname.startsWith('/') || parsed.pathname.includes('//')) {
    return null;
  }

  const decodedPathname = safeDecodePath(parsed.pathname);
  if (decodedPathname === null) {
    return null;
  }
  if (
    decodedPathname.includes('\\')
    || hasControlChars(decodedPathname)
    || !decodedPathname.startsWith('/')
    || decodedPathname.includes('//')
    || hasDotSegments(decodedPathname)
  ) {
    return null;
  }

  let normalizedDecodedPathname: string;
  try {
    const decodedParsed = new URL(decodedPathname, SYNTHETIC_ORIGIN);
    if (decodedParsed.origin !== SYNTHETIC_ORIGIN) {
      return null;
    }
    normalizedDecodedPathname = decodedParsed.pathname;
  } catch {
    return null;
  }

  if (
    isAuthApiPath(rawPathname)
    || isAuthApiPath(parsed.pathname)
    || isAuthApiPath(decodedPathname)
    || isAuthApiPath(normalizedDecodedPathname)
  ) {
    return null;
  }

  return raw;
}

export function saveIntendedPath(path: string | null | undefined): string | null {
  const sanitized = sanitizeReturnPath(path);
  if (!sanitized) {
    safeRemoveItem(() => window.sessionStorage, INTENDED_PATH_STORAGE_KEY, {
      owner: 'auth',
      key: INTENDED_PATH_STORAGE_KEY,
      workflowCritical: true,
    });
    return null;
  }

  safeSetItem(() => window.sessionStorage, INTENDED_PATH_STORAGE_KEY, sanitized, {
    owner: 'auth',
    key: INTENDED_PATH_STORAGE_KEY,
    workflowCritical: true,
  });
  return sanitized;
}

export function peekIntendedPath(): string | null {
  const stored = safeGetItem(() => window.sessionStorage, INTENDED_PATH_STORAGE_KEY, {
    owner: 'auth',
    key: INTENDED_PATH_STORAGE_KEY,
    workflowCritical: true,
  });
  if (!stored.ok) {
    return null;
  }
  return sanitizeReturnPath(stored.value);
}

export function consumeIntendedPath(): string | null {
  const stored = safeGetItem(() => window.sessionStorage, INTENDED_PATH_STORAGE_KEY, {
    owner: 'auth',
    key: INTENDED_PATH_STORAGE_KEY,
    workflowCritical: true,
  });
  if (!stored.ok || stored.value === null) {
    return null;
  }

  safeRemoveItem(() => window.sessionStorage, INTENDED_PATH_STORAGE_KEY, {
    owner: 'auth',
    key: INTENDED_PATH_STORAGE_KEY,
    workflowCritical: true,
  });

  return sanitizeReturnPath(stored.value);
}

export function clearIntendedPath(): void {
  safeRemoveItem(() => window.sessionStorage, INTENDED_PATH_STORAGE_KEY, {
    owner: 'auth',
    key: INTENDED_PATH_STORAGE_KEY,
    workflowCritical: true,
  });
}

export function buildLoginUrl(returnTo?: string | null): string {
  const sanitized = sanitizeReturnPath(returnTo, { maxLength: MAX_COOKIE_RETURN_PATH_LENGTH });
  if (!sanitized || sanitized === '/') {
    return '/api/auth/login';
  }
  return `/api/auth/login?return_to=${encodeURIComponent(sanitized)}`;
}
