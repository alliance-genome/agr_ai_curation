// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import App from './App';

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  window.localStorage.clear();
});

it('styles drawer labels through the selected theme and preserves selection emphasis', () => {
  vi.stubEnv('VITE_DEV_MODE', 'true');
  render(<App />);

  const summary = screen.getByText('Summary');
  const conversation = screen.getByText('Conversation');
  expect(getComputedStyle(summary).fontWeight).toBe('600');
  expect(getComputedStyle(conversation).fontWeight).toBe('400');
  expect(getComputedStyle(summary).color).toBe('rgb(176, 176, 176)');

  fireEvent.click(screen.getByLabelText('Switch to light mode'));
  expect(getComputedStyle(summary).color).toBe('rgb(81, 96, 111)');
  expect(screen.getByLabelText('Switch to dark mode')).toBeDefined();
});
