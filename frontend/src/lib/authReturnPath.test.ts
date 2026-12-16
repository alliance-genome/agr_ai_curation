import { beforeEach, describe, expect, it } from 'vitest';

import {
  INTENDED_PATH_STORAGE_KEY,
  MAX_COOKIE_RETURN_PATH_LENGTH,
  MAX_SESSION_RETURN_PATH_LENGTH,
  buildLoginUrl,
  consumeIntendedPath,
  peekIntendedPath,
  sanitizeReturnPath,
  saveIntendedPath,
} from './authReturnPath';

describe('authReturnPath', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it.each([
    '/',
    '/open?reference=AGRKB:101000001310396',
    '/open?reference=AGRKB%3A1&reference=PMID%3A2',
    '/weaviate/add-literature?reference=PMID:12345678',
    '/curation?view=mine#section',
    '/paper/%CE%B1',
  ])('accepts valid same-origin relative path %s', (validPath) => {
    expect(sanitizeReturnPath(validPath)).toBe(validPath);
  });

  it.each([
    null,
    undefined,
    '',
    '   ',
    ' /open?reference=AGRKB:1',
    'https://evil.example/open',
    'http://evil.example/open',
    '//evil.example/open',
    '///evil.example/open',
    '/\\evil.example',
    '\\/evil.example',
    '/%5cevil.example',
    '/%2f/evil.example',
    '/.//evil.example',
    '/foo/..//evil.example',
    '/open?reference=α',
    '/open#section—1',
    'javascript:alert(1)',
    '/open\r\nLocation: https://evil.example',
    '/open\x00?reference=AGRKB:1',
    '/api/auth',
    '/api/auth/login',
    '/api/auth/callback?code=1&state=2',
    '/API/AUTH/login',
    '/api/auth%2flogin',
    '/foo/../api/auth/login',
    `/${'a'.repeat(MAX_SESSION_RETURN_PATH_LENGTH + 1)}`,
  ])('rejects invalid or unsafe return path %s', (invalidPath) => {
    expect(sanitizeReturnPath(invalidPath)).toBeNull();
  });

  it('saves, peeks, and consumes valid intendedPath once without looping', () => {
    expect(saveIntendedPath('/open?reference=AGRKB:101000001310396')).toBe(
      '/open?reference=AGRKB:101000001310396',
    );
    expect(sessionStorage.getItem(INTENDED_PATH_STORAGE_KEY)).toBe(
      '/open?reference=AGRKB:101000001310396',
    );
    expect(peekIntendedPath()).toBe('/open?reference=AGRKB:101000001310396');

    expect(consumeIntendedPath()).toBe('/open?reference=AGRKB:101000001310396');
    expect(sessionStorage.getItem(INTENDED_PATH_STORAGE_KEY)).toBeNull();
    expect(consumeIntendedPath()).toBeNull();
  });

  it('clears tampered sessionStorage values when consumed', () => {
    sessionStorage.setItem(INTENDED_PATH_STORAGE_KEY, '//evil.example/phish');
    expect(peekIntendedPath()).toBeNull();
    expect(consumeIntendedPath()).toBeNull();
    expect(sessionStorage.getItem(INTENDED_PATH_STORAGE_KEY)).toBeNull();
  });

  it('builds safe /api/auth/login URLs with encoded return_to only for valid non-root paths', () => {
    expect(buildLoginUrl(undefined)).toBe('/api/auth/login');
    expect(buildLoginUrl('/')).toBe('/api/auth/login');
    expect(buildLoginUrl('//evil.example')).toBe('/api/auth/login');
    expect(buildLoginUrl('/api/auth/login')).toBe('/api/auth/login');
    expect(buildLoginUrl('/open?reference=AGRKB:101000001310396')).toBe(
      '/api/auth/login?return_to=%2Fopen%3Freference%3DAGRKB%3A101000001310396',
    );
  });

  it('preserves >2048-char reference deep links in sessionStorage while omitting cookie-unsafe return_to from login URL', () => {
    const longQuery = Array.from(
      { length: 75 },
      (_, index) => `reference=AGRKB:${101000001310000 + index}`,
    ).join('&');
    const longDeepLink = `/open?${longQuery}`;
    expect(longDeepLink.length).toBeGreaterThan(MAX_COOKIE_RETURN_PATH_LENGTH);

    expect(saveIntendedPath(longDeepLink)).toBe(longDeepLink);
    expect(sessionStorage.getItem(INTENDED_PATH_STORAGE_KEY)).toBe(longDeepLink);
    expect(buildLoginUrl(longDeepLink)).toBe('/api/auth/login');
    expect(consumeIntendedPath()).toBe(longDeepLink);
    expect(sessionStorage.getItem(INTENDED_PATH_STORAGE_KEY)).toBeNull();
  });
});
