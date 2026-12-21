import React from 'react';
import { render, screen, waitFor, act, fireEvent } from '@testing-library/react';
import { MemoryRouter, Outlet, useLocation } from 'react-router-dom';
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest';

import App, {
  ANSWER_READY_TITLE_PREFIX,
  AppContent,
  buildGlobalFeedbackSessionId,
  ProtectedRoutes,
  queryClient,
} from './App';
import { getChatLocalStorageKeys } from './lib/chatCacheKeys';
import { ThemeModeProvider, THEME_MODE_STORAGE_KEY } from './contexts/ThemeModeContext';
import { isAppBarRouteActive } from './components/common/buttonStyles';
import { GLOBAL_TOAST_EVENT } from './lib/globalNotifications';
import { registerQueryClientResetHandler } from './lib/queryClientReset';
import { CHAT_RUN_TERMINAL_EVENT } from './hooks/useChatStream';
import { POPUP_CHANGELOG_ENTRY } from './content/changelog';

const mockUseAuth = vi.hoisted(() => vi.fn());

vi.mock('./contexts/AuthContext', () => ({
  useAuth: () => mockUseAuth(),
  AuthProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

vi.mock('./config/version', () => ({
  getVersionDisplay: () => 'vtest',
  getFullVersionInfo: () => 'Version test',
}));

vi.mock('./components/LogoutDialog', () => ({
  default: () => null,
}));

vi.mock('./components/weaviate/WeaviateNavIcon', () => ({
  default: () => <div data-testid="weaviate-nav" />,
}));

vi.mock('./components/BatchNavIcon', () => ({
  default: () => <div data-testid="batch-nav" />,
}));

vi.mock('./components/weaviate/WeaviateLayout', () => ({
  default: () => (
    <div data-testid="weaviate-layout">
      <Outlet />
    </div>
  ),
}));

vi.mock('./pages/weaviate/Settings', () => ({ default: () => <div>Settings</div> }));
vi.mock('./pages/weaviate/DocumentDetail', () => ({ default: () => <div>Document Detail</div> }));
vi.mock('./pages/weaviate/DocumentsPage', () => ({ default: () => <div>Documents Page</div> }));
vi.mock('./pages/weaviate/AddLiteraturePage', () => ({ default: () => <div>Add Literature Page</div> }));
vi.mock('./pages/weaviate/Dashboard', () => ({ default: () => <div>Dashboard</div> }));
vi.mock('./pages/weaviate/settings/EmbeddingsSettings', () => ({ default: () => <div>Embeddings</div> }));
vi.mock('./pages/weaviate/settings/DatabaseSettings', () => ({ default: () => <div>Database</div> }));
vi.mock('./pages/weaviate/settings/SchemaSettings', () => ({ default: () => <div>Schema</div> }));
vi.mock('./pages/weaviate/settings/ChunkingSettings', () => ({ default: () => <div>Chunking</div> }));
vi.mock('./pages/HomePage', () => ({
  default: function MockHomePage() {
    const location = useLocation();
    return <div data-testid="home-page">Home{location.search}</div>;
  },
}));
vi.mock('./pages/OpenReferencePage', () => ({
  default: function MockOpenReferencePage() {
    const location = useLocation();
    return <div data-testid="open-reference-page">Open{location.search}</div>;
  },
}));
vi.mock('./pages/AgentStudioPage', () => ({ default: () => <div>Agent Studio</div> }));
vi.mock('./contexts/AgentMetadataContext', () => ({
  AgentMetadataProvider: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="agent-metadata-provider">{children}</div>
  ),
}));
vi.mock('./pages/BatchPage', () => ({ default: () => <div>Batch</div> }));
vi.mock('./pages/ChangelogPage', () => ({ default: () => <div>Changelog Page</div> }));
vi.mock('./pages/CurationInventoryPage', () => ({ default: () => <div>Curation Inventory Page</div> }));
vi.mock('./features/history/HistoryPage', () => ({ default: () => <div>History Page</div> }));
vi.mock('./components/pdfViewer/PersistentPdfWorkspaceLayout', () => ({
  default: () => (
    <div data-testid="persistent-pdf-workspace-layout">
      <Outlet />
    </div>
  ),
}));

const renderAppContent = (path = '/') =>
  render(
    <ThemeModeProvider>
      <MemoryRouter initialEntries={[path]}>
        <AppContent />
      </MemoryRouter>
    </ThemeModeProvider>
  );

const renderProtectedRoutes = (path = '/') =>
  render(
    <ThemeModeProvider>
      <MemoryRouter initialEntries={[path]}>
        <ProtectedRoutes>
          <div>Protected content</div>
        </ProtectedRoutes>
      </MemoryRouter>
    </ThemeModeProvider>
  );

const jsonResponse = (payload: unknown): Response =>
  new Response(JSON.stringify(payload), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });

describe('global query freshness', () => {
  afterEach(() => {
    delete window.__APP_RUNTIME_CONFIG__;
  });

  it('keeps ordinary query results fresh for 30 seconds by default', () => {
    expect(queryClient.getDefaultOptions().queries?.staleTime).toBe(30_000);
  });

  it.each(['0', '7500'])('applies a runtime freshness interval of %s ms', async (value) => {
    window.__APP_RUNTIME_CONFIG__ = { VITE_QUERY_STALE_TIME_MS: value };
    vi.resetModules();
    const { queryClient: configuredClient } = await import('./App');
    expect(configuredClient.getDefaultOptions().queries?.staleTime).toBe(Number(value));
  });

  it('rejects an invalid runtime freshness interval', async () => {
    window.__APP_RUNTIME_CONFIG__ = { VITE_QUERY_STALE_TIME_MS: '-1' };
    vi.resetModules();
    await expect(import('./App')).rejects.toThrow('VITE_QUERY_STALE_TIME_MS');
  });
});

describe('AppContent global notifications', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    queryClient.clear();
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem(`changelog:last-seen:user-1`, POPUP_CHANGELOG_ENTRY!.id);
    mockUseAuth.mockReturnValue({
      user: { uid: 'user-1', name: 'Test User' },
      logout: vi.fn().mockResolvedValue(undefined),
      isAuthenticated: true,
    });
  });

  afterEach(() => {
    queryClient.clear();
    vi.unstubAllEnvs();
    vi.useRealTimers();
  });

  it('shows a global snackbar when a global toast event is emitted', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    renderAppContent('/agent-studio');

    window.dispatchEvent(
      new CustomEvent(GLOBAL_TOAST_EVENT, {
        detail: { message: 'Global toast arrived', severity: 'success' },
      })
    );

    expect(await screen.findByText('Global toast arrived')).toBeInTheDocument();
  });

  it('shows a chat completion toast with a return action when a run finishes off the chat page', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    const view = renderAppContent('/weaviate/documents');
    expect(await screen.findByText('Documents Page')).toBeInTheDocument();

    act(() => {
      window.dispatchEvent(
        new CustomEvent(CHAT_RUN_TERMINAL_EVENT, {
          detail: {
            sessionId: 'session-finished',
            runKind: 'chat',
            status: 'completed',
            eventStreamVersion: 7,
          },
        },
      ));
    });
    view.rerender(
      <ThemeModeProvider>
        <MemoryRouter initialEntries={['/weaviate/documents']}>
          <AppContent />
        </MemoryRouter>
      </ThemeModeProvider>
    );

    expect(await screen.findByText('Curation chat finished.')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Open chat' }));
    expect(await screen.findByTestId('persistent-pdf-workspace-layout')).toBeInTheDocument();
    expect(screen.getByTestId('home-page')).toHaveTextContent('Home?session=session-finished');
  });

  it('dismisses the completion toast after six seconds', async () => {
    vi.useFakeTimers();
    renderAppContent('/agent-studio');
    await act(async () => {
      window.dispatchEvent(new CustomEvent(CHAT_RUN_TERMINAL_EVENT, {
        detail: { sessionId: 'finished', runKind: 'chat', status: 'completed', eventStreamVersion: 1 },
      }));
    });

    await act(async () => { await vi.advanceTimersByTimeAsync(5999); });
    expect(screen.getByRole('button', { name: 'Open chat' })).toBeVisible();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    // Let the snackbar finish its exit transition.
    await act(async () => { await vi.advanceTimersByTimeAsync(300); });
    expect(screen.queryByText('Curation chat finished.')).not.toBeInTheDocument();
  });

  it('shows a flow completion toast with a return action when a flow finishes off the chat page', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    const view = renderAppContent('/weaviate/documents');
    expect(await screen.findByText('Documents Page')).toBeInTheDocument();

    act(() => {
      window.dispatchEvent(
        new CustomEvent(CHAT_RUN_TERMINAL_EVENT, {
          detail: {
            sessionId: 'flow-session-finished',
            runKind: 'flow',
            status: 'completed',
            eventStreamVersion: 3,
          },
        },
      ));
    });
    view.rerender(
      <ThemeModeProvider>
        <MemoryRouter initialEntries={['/weaviate/documents']}>
          <AppContent />
        </MemoryRouter>
      </ThemeModeProvider>
    );

    expect(await screen.findByText('Curation flow finished.')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Open flow' }));
    expect(await screen.findByTestId('persistent-pdf-workspace-layout')).toBeInTheDocument();
    expect(screen.getByTestId('home-page')).toHaveTextContent('Home?session=flow-session-finished');
  });

  it('does not show a chat completion toast when the curator is already on the chat page', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    const view = renderAppContent('/');
    expect(await screen.findByTestId('persistent-pdf-workspace-layout')).toBeInTheDocument();

    act(() => {
      window.dispatchEvent(
        new CustomEvent(CHAT_RUN_TERMINAL_EVENT, {
          detail: {
            sessionId: 'session-visible',
            runKind: 'chat',
            status: 'completed',
            eventStreamVersion: 8,
          },
        },
      ));
    });
    view.rerender(
      <ThemeModeProvider>
        <MemoryRouter initialEntries={['/']}>
          <AppContent />
        </MemoryRouter>
      </ThemeModeProvider>
    );

    await waitFor(() => {
      expect(screen.queryByText('Curation chat finished.')).not.toBeInTheDocument();
    });
  });

  it('does not show a chat completion toast for terminal error events', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    const view = renderAppContent('/weaviate/documents');
    expect(await screen.findByText('Documents Page')).toBeInTheDocument();

    act(() => {
      window.dispatchEvent(
        new CustomEvent(CHAT_RUN_TERMINAL_EVENT, {
          detail: {
            sessionId: 'session-error',
            runKind: 'chat',
            status: 'error',
            eventStreamVersion: 9,
          },
        },
      ));
    });
    view.rerender(
      <ThemeModeProvider>
        <MemoryRouter initialEntries={['/weaviate/documents']}>
          <AppContent />
        </MemoryRouter>
      </ThemeModeProvider>
    );

    await waitFor(() => {
      expect(screen.queryByText('Curation chat finished.')).not.toBeInTheDocument();
      expect(screen.queryByText('Curation chat finished with errors.')).not.toBeInTheDocument();
    });
  });

  it('shows changelog once per user and persists dismissal', async () => {
    localStorage.removeItem(`changelog:last-seen:user-1`);

    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    const firstRender = renderAppContent('/');
    expect(await screen.findByText(`What's New: v${POPUP_CHANGELOG_ENTRY!.version}`)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => {
      expect(localStorage.getItem('changelog:last-seen:user-1')).toBe(POPUP_CHANGELOG_ENTRY!.id);
    });

    firstRender.unmount();
    renderAppContent('/');
    expect(screen.queryByText(`What's New: v${POPUP_CHANGELOG_ENTRY!.version}`)).not.toBeInTheDocument();
  });

  it('renders the add literature route without the changelog popup', async () => {
    localStorage.removeItem(`changelog:last-seen:user-1`);

    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    renderAppContent('/weaviate/add-literature/');

    expect(await screen.findByText('Add Literature Page')).toBeInTheDocument();
    expect(screen.queryByText(`What's New: v${POPUP_CHANGELOG_ENTRY!.version}`)).not.toBeInTheDocument();
  });

  it('uses the v0.15.1 release notes for the changelog popup', () => {
    expect(POPUP_CHANGELOG_ENTRY?.id).toBe('2026-12-16-v0.15.1');
    expect(POPUP_CHANGELOG_ENTRY?.version).toBe('0.15.1');
  });

  it('seeds existing PDF terminal jobs and only toasts new terminal updates on subsequent polls', async () => {
    vi.useFakeTimers();

    let pdfPoll = 0;
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        pdfPoll += 1;
        if (pdfPoll === 1) {
          return jsonResponse({
            jobs: [{ job_id: 'seed-job', status: 'completed', filename: 'seed.pdf', document_id: 'seed-doc' }],
          });
        }
        return jsonResponse({
          jobs: [
            { job_id: 'seed-job', status: 'completed', filename: 'seed.pdf', document_id: 'seed-doc' },
            { job_id: 'new-job', status: 'completed', filename: 'new.pdf', document_id: 'new-doc' },
          ],
        });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    renderAppContent('/');

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(global.fetch).toHaveBeenCalled();
    expect(global.fetch).toHaveBeenCalledWith(
      '/api/weaviate/pdf-jobs?window_days=7&limit=50&offset=0',
      expect.objectContaining({ credentials: 'include', signal: expect.any(AbortSignal) }),
    );
    expect(screen.queryByText('PDF processing completed: seed.pdf')).not.toBeInTheDocument();

    await act(async () => {
      vi.advanceTimersByTime(10000);
      await Promise.resolve();
    });

    expect(screen.getByText('PDF processing completed: new.pdf')).toBeInTheDocument();
  });

  it('leaves PDF job polling to Add Literature on the add literature route', async () => {
    vi.useFakeTimers();

    let pdfPoll = 0;
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        pdfPoll += 1;
        return jsonResponse({
          jobs: [{ job_id: 'active-add-literature', status: 'completed', filename: 'queued-from-add-literature.pdf', document_id: 'doc-add-lit' }],
        });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    renderAppContent('/weaviate/add-literature');

    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByText('Add Literature Page')).toBeInTheDocument();
    expect(pdfPoll).toBe(0);
    expect(screen.queryByText('PDF processing completed: queued-from-add-literature.pdf')).not.toBeInTheDocument();

    await act(async () => {
      vi.advanceTimersByTime(10000);
      await Promise.resolve();
    });

    expect(pdfPoll).toBe(0);
    expect(screen.queryByText('PDF processing completed: queued-from-add-literature.pdf')).not.toBeInTheDocument();
  });

  it('ignores failed PDF snapshots when cancellation has been requested', async () => {
    vi.useFakeTimers();

    let pdfPoll = 0;
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        pdfPoll += 1;
        if (pdfPoll === 1) {
          return jsonResponse({ jobs: [] });
        }
        return jsonResponse({
          jobs: [
            { job_id: 'cancel-job', status: 'failed', filename: 'cancel-me.pdf', document_id: 'cancel-doc', cancel_requested: true },
            { job_id: 'cancel-job', status: 'cancelled', filename: 'cancel-me.pdf', document_id: 'cancel-doc', cancel_requested: true },
          ],
        });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    renderAppContent('/');

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(global.fetch).toHaveBeenCalled();
    expect(screen.queryByText('PDF processing failed: cancel-me.pdf')).not.toBeInTheDocument();

    await act(async () => {
      vi.advanceTimersByTime(10000);
      await Promise.resolve();
    });

    expect(screen.queryByText('PDF processing failed: cancel-me.pdf')).not.toBeInTheDocument();
    expect(screen.getByText('PDF processing cancelled: cancel-me.pdf')).toBeInTheDocument();
  });

  it('retains terminal continuation after failure and seeds every initial page without old toasts', async () => {
    vi.useFakeTimers();
    const urls: string[] = [];
    let terminalRequests = 0;
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (!url.includes('/api/batches/terminals')) return jsonResponse({ jobs: [], batches: [], next_cursor: null });
      urls.push(url);
      terminalRequests += 1;
      if (terminalRequests === 2) return new Response('', { status: 503 });
      return jsonResponse({
        batches: [{ id: terminalRequests === 1 ? 'old-1' : terminalRequests === 4 ? 'new' : 'old-2', status: 'completed',
          flow_name: 'Historical', completed_documents: 1, total_documents: 1, failed_documents: 0 }],
        next_cursor: terminalRequests === 1 ? 'page-two' : null,
        coverage: 'recent_window', window_start: '2026-01-01T00:00:00Z', window_end: '2026-01-02T00:00:00Z',
      });
    });
    renderAppContent('/');
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(urls).toEqual(['/api/batches/terminals?limit=20']);
    for (let tick = 0; tick < 2; tick += 1) {
      await act(async () => { vi.advanceTimersByTime(10000); await Promise.resolve(); });
    }
    expect(urls).toEqual(['/api/batches/terminals?limit=20', '/api/batches/terminals?limit=20&cursor=page-two', '/api/batches/terminals?limit=20&cursor=page-two']);
    expect(screen.queryByText(/Batch completed/)).not.toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(10000); await Promise.resolve(); });
    expect(screen.getByText('Batch completed (Historical): 1/1 succeeded, 0 failed')).toBeInTheDocument();
  });

  it('skips PDF job polling on Add Literature and keeps batch polling on batch routes', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    renderAppContent('/weaviate/add-literature');
    await waitFor(() => {
      const urls = vi.mocked(global.fetch).mock.calls.map(([url]) => String(url));
      expect(urls.some((url) => url.includes('/api/weaviate/pdf-jobs'))).toBe(false);
      expect(urls.some((url) => url.includes('/api/batches'))).toBe(true);
    });

    vi.clearAllMocks();

    renderAppContent('/weaviate/documents');
    await waitFor(() => {
      const urls = vi.mocked(global.fetch).mock.calls.map(([url]) => String(url));
      expect(urls.some((url) => url.includes('/api/weaviate/pdf-jobs'))).toBe(true);
      expect(urls.some((url) => url.includes('/api/batches'))).toBe(true);
    });

    vi.clearAllMocks();

    renderAppContent('/batch');
    await waitFor(() => {
      const urls = vi.mocked(global.fetch).mock.calls.map(([url]) => String(url));
      expect(urls.some((url) => url.includes('/api/weaviate/pdf-jobs'))).toBe(true);
      expect(urls.some((url) => url.includes('/api/batches'))).toBe(true);
    });
  });

  it('renders the Curation nav link and inventory route', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    renderAppContent('/curation');

    expect(await screen.findByText('Curation Inventory Page')).toBeInTheDocument();
    expect(screen.getByText('Curation')).toBeInTheDocument();
  });

  it('renders the Chat History nav link and history route', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    renderAppContent('/history');

    expect(await screen.findByText('History Page')).toBeInTheDocument();
    expect(screen.getByText('Chat History')).toBeInTheDocument();
  });

  it.each([
    { path: '/', activeLinkName: 'Home', inactiveLinkName: 'Curation' },
    { path: '/agent-studio', activeLinkName: 'Agent Studio', inactiveLinkName: 'Home' },
    { path: '/curation', activeLinkName: 'Curation', inactiveLinkName: 'Home' },
    { path: '/curation/session-1', activeLinkName: 'Curation', inactiveLinkName: 'Home' },
    { path: '/history', activeLinkName: 'Chat History', inactiveLinkName: 'Curation' },
    { path: '/changelog', activeLinkName: 'Changelog', inactiveLinkName: 'Home' },
  ])(
    'marks the active AppBar navigation link with aria-current="page" on $path',
    async ({ path, activeLinkName, inactiveLinkName }) => {
      vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/weaviate/pdf-jobs')) {
          return jsonResponse({ jobs: [] });
        }
        if (url.includes('/api/batches')) {
          return jsonResponse({
            batches: [],
            next_cursor: null,
            coverage: 'recent_window',
            window_start: '2026-10-17T00:00:00Z',
            window_end: '2026-10-17T01:00:00Z',
          });
        }
        return jsonResponse({});
      });

      renderAppContent(path);

      const activeLink = await screen.findByRole('link', { name: activeLinkName });
      const inactiveLink = screen.getByRole('link', { name: inactiveLinkName });
      expect(activeLink).toHaveAttribute('aria-current', 'page');
      expect(inactiveLink).not.toHaveAttribute('aria-current');
    },
  );

  it('matches exact and nested AppBar routes without matching sibling path prefixes', () => {
    expect(isAppBarRouteActive('/batch', '/batch')).toBe(true);
    expect(isAppBarRouteActive('/batch/run-123', '/batch')).toBe(true);
    expect(isAppBarRouteActive('/curation/session-1', '/curation')).toBe(true);
    expect(isAppBarRouteActive('/curation-other', '/curation')).toBe(false);
    expect(isAppBarRouteActive('/batch-other', '/batch')).toBe(false);
  });

  describe('Benchmark nav link', () => {
    const mockNavFetch = () => {
      vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/weaviate/pdf-jobs')) {
          return jsonResponse({ jobs: [] });
        }
        if (url.includes('/api/batches')) {
          return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
        }
        return jsonResponse({});
      });
    };

    afterEach(() => {
      delete window.__APP_RUNTIME_CONFIG__;
    });

    it('opens the configured benchmark portal in a new tab between Curation and Chat History', async () => {
      mockNavFetch();
      window.__APP_RUNTIME_CONFIG__ = {
        VITE_BENCHMARK_PORTAL_URL: 'https://benchmark.example.org',
      };

      renderAppContent('/');

      const benchmarkLink = await screen.findByRole('link', { name: 'Benchmark (opens in a new tab)' });
      expect(benchmarkLink).toHaveAttribute('href', 'https://benchmark.example.org');
      expect(benchmarkLink).toHaveAttribute('target', '_blank');
      expect(benchmarkLink).toHaveAttribute('rel', 'noopener noreferrer');
      expect(benchmarkLink).toHaveTextContent('Benchmark');

      const curationLink = screen.getByRole('link', { name: 'Curation' });
      const chatHistoryLink = screen.getByRole('link', { name: 'Chat History' });
      expect(curationLink.nextElementSibling).toBe(benchmarkLink);
      expect(benchmarkLink.nextElementSibling).toBe(chatHistoryLink);
    });

    it('hides the link when the benchmark portal address is not configured', async () => {
      mockNavFetch();
      vi.stubEnv('VITE_BENCHMARK_PORTAL_URL', '');
      window.__APP_RUNTIME_CONFIG__ = { VITE_BENCHMARK_PORTAL_URL: '  ' };

      renderAppContent('/');

      expect(await screen.findByRole('link', { name: 'Curation' })).toBeInTheDocument();
      expect(screen.queryByText('Benchmark')).not.toBeInTheDocument();
      expect(screen.queryByRole('link', { name: /benchmark/i })).not.toBeInTheDocument();
    });
  });

  it('renders the header theme toggle and persists changes', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    renderAppContent('/');

    const toggle = await screen.findByRole('button', { name: 'Switch to light mode' });
    fireEvent.click(toggle);

    expect(localStorage.getItem(THEME_MODE_STORAGE_KEY)).toBe('light');
    expect(screen.getByRole('button', { name: 'Switch to dark mode' })).toBeInTheDocument();
  });

  it('clears the singleton react-query cache when the authenticated user changes', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });

    const view = renderAppContent('/');
    await waitFor(() => {
      expect(screen.getByText('Test User')).toBeInTheDocument();
    });

    act(() => window.dispatchEvent(new CustomEvent(GLOBAL_TOAST_EVENT, {
      detail: { message: 'Private previous-user notification', severity: 'info' },
    })));
    expect(screen.getByText('Private previous-user notification')).toBeInTheDocument();
    queryClient.setQueryData(['documents'], { id: 'doc-1' });
    expect(queryClient.getQueryData(['documents'])).toEqual({ id: 'doc-1' });
    const resetSpy = vi.fn();
    const unregisterReset = registerQueryClientResetHandler(resetSpy);

    mockUseAuth.mockReturnValue({
      user: { uid: 'user-2', name: 'Another User' },
      logout: vi.fn().mockResolvedValue(undefined),
      isAuthenticated: true,
    });

    try {
      await act(async () => {
        view.rerender(
          <ThemeModeProvider>
            <MemoryRouter initialEntries={['/']}>
              <AppContent />
            </MemoryRouter>
          </ThemeModeProvider>
        );
        await Promise.resolve();
      });

      expect(queryClient.getQueryData(['documents'])).toBeUndefined();
      expect(resetSpy).toHaveBeenCalledWith(queryClient);
      expect(screen.queryByText('Private previous-user notification')).not.toBeInTheDocument();
    } finally {
      unregisterReset();
    }
  });

  it('invalidates previous identity before child passive unmount cleanup on ProtectedRoutes user switch and preserves queries on initial login', async () => {
    const events: string[] = [];
    const unregisterReset = registerQueryClientResetHandler(() => {
      events.push('reset');
    });

    function ChildWithPassiveCleanup() {
      React.useEffect(() => () => {
        events.push('child-passive-cleanup');
      }, []);
      return <div>Authenticated child</div>;
    }

    try {
      queryClient.setQueryData(['connections-health'], { status: 'degraded' });
      mockUseAuth.mockReturnValue({
        user: null,
        logout: vi.fn().mockResolvedValue(undefined),
        isAuthenticated: false,
        isLoading: true,
        authUnavailable: false,
        retryAuth: vi.fn().mockResolvedValue(undefined),
        login: vi.fn(),
      });

      const view = render(
        <ThemeModeProvider>
          <MemoryRouter initialEntries={['/']}>
            <ProtectedRoutes>
              <ChildWithPassiveCleanup />
            </ProtectedRoutes>
          </MemoryRouter>
        </ThemeModeProvider>
      );

      // Initial login (null -> user-1) must NOT clear pre-auth queries like connections-health.
      mockUseAuth.mockReturnValue({
        user: { uid: 'user-1', name: 'User One' },
        logout: vi.fn().mockResolvedValue(undefined),
        isAuthenticated: true,
        isLoading: false,
        authUnavailable: false,
        retryAuth: vi.fn().mockResolvedValue(undefined),
        login: vi.fn(),
      });
      await act(async () => {
        view.rerender(
          <ThemeModeProvider>
            <MemoryRouter initialEntries={['/']}>
              <ProtectedRoutes>
                <ChildWithPassiveCleanup />
              </ProtectedRoutes>
            </MemoryRouter>
          </ThemeModeProvider>
        );
      });
      expect(screen.getByText('Authenticated child')).toBeInTheDocument();
      expect(queryClient.getQueryData(['connections-health'])).toEqual({ status: 'degraded' });
      expect(events).toEqual([]);

      // Direct switch (user-1 -> user-2) must fire reset BEFORE child passive unmount cleanup.
      mockUseAuth.mockReturnValue({
        user: { uid: 'user-2', name: 'User Two' },
        logout: vi.fn().mockResolvedValue(undefined),
        isAuthenticated: true,
        isLoading: false,
        authUnavailable: false,
        retryAuth: vi.fn().mockResolvedValue(undefined),
        login: vi.fn(),
      });
      await act(async () => {
        view.rerender(
          <ThemeModeProvider>
            <MemoryRouter initialEntries={['/']}>
              <ProtectedRoutes>
                <ChildWithPassiveCleanup />
              </ProtectedRoutes>
            </MemoryRouter>
          </ThemeModeProvider>
        );
      });
      expect(queryClient.getQueryData(['connections-health'])).toBeUndefined();
      expect(events).toEqual(['reset', 'child-passive-cleanup']);
    } finally {
      unregisterReset();
    }
  });
});

describe('ProtectedRoutes logout suppression', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
  });

  it('does not re-trigger login after logout state propagates across renders', async () => {
    const login = vi.fn();

    mockUseAuth.mockReturnValue({
      isAuthenticated: false,
      isLoading: true,
      login,
      logout: vi.fn().mockResolvedValue(undefined),
      user: null,
    });
    sessionStorage.setItem('justLoggedOut', 'true');

    const view = renderProtectedRoutes('/agent-studio?tab=queued');

    await act(async () => {
      await Promise.resolve();
    });

    expect(login).not.toHaveBeenCalled();
    expect(sessionStorage.getItem('justLoggedOut')).toBeNull();

    mockUseAuth.mockReturnValue({
      isAuthenticated: false,
      isLoading: false,
      login,
      logout: vi.fn().mockResolvedValue(undefined),
      user: null,
    });

    await act(async () => {
      view.rerender(
        <ThemeModeProvider>
          <MemoryRouter initialEntries={['/agent-studio?tab=queued']}>
            <ProtectedRoutes>
              <div>Protected content</div>
            </ProtectedRoutes>
          </MemoryRouter>
        </ThemeModeProvider>
      );
      await Promise.resolve();
    });

    expect(login).not.toHaveBeenCalled();
    expect(sessionStorage.getItem('intendedPath')).toBeNull();

    const resumedLogin = vi.fn();

    mockUseAuth.mockReturnValue({
      isAuthenticated: false,
      isLoading: false,
      login: resumedLogin,
      logout: vi.fn().mockResolvedValue(undefined),
      user: null,
    });

    await act(async () => {
      view.rerender(
        <ThemeModeProvider>
          <MemoryRouter initialEntries={['/agent-studio?tab=queued']}>
            <ProtectedRoutes>
              <div>Protected content</div>
            </ProtectedRoutes>
          </MemoryRouter>
        </ThemeModeProvider>
      );
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(resumedLogin).toHaveBeenCalledTimes(1);
    });
    expect(sessionStorage.getItem('intendedPath')).toBe('/agent-studio?tab=queued');
  });

  it('keeps logout suppression when auth flips from authenticated to unauthenticated', async () => {
    const login = vi.fn();

    mockUseAuth.mockReturnValue({
      isAuthenticated: true,
      isLoading: false,
      login,
      logout: vi.fn().mockResolvedValue(undefined),
      user: null,
    });
    sessionStorage.setItem('justLoggedOut', 'true');

    const view = renderProtectedRoutes('/agent-studio?tab=queued');

    await act(async () => {
      await Promise.resolve();
    });

    expect(login).not.toHaveBeenCalled();
    expect(sessionStorage.getItem('justLoggedOut')).toBeNull();

    mockUseAuth.mockReturnValue({
      isAuthenticated: false,
      isLoading: false,
      login,
      logout: vi.fn().mockResolvedValue(undefined),
      user: null,
    });

    await act(async () => {
      view.rerender(
        <ThemeModeProvider>
          <MemoryRouter initialEntries={['/agent-studio?tab=queued']}>
            <ProtectedRoutes>
              <div>Protected content</div>
            </ProtectedRoutes>
          </MemoryRouter>
        </ThemeModeProvider>
      );
      await Promise.resolve();
    });

    expect(login).not.toHaveBeenCalled();
  });

  it('still redirects unauthenticated users to login when no logout suppression is active', async () => {
    const login = vi.fn();

    mockUseAuth.mockReturnValue({
      isAuthenticated: false,
      isLoading: false,
      login,
      logout: vi.fn().mockResolvedValue(undefined),
      user: null,
    });

    renderProtectedRoutes('/curation?view=mine');

    await waitFor(() => {
      expect(login).toHaveBeenCalledTimes(1);
    });
    expect(sessionStorage.getItem('intendedPath')).toBe('/curation?view=mine');
  });

  it('restores a validated intendedPath once after authentication and clears sessionStorage', async () => {
    sessionStorage.setItem('intendedPath', '/open?reference=AGRKB:101000001310396');
    mockUseAuth.mockReturnValue({
      isAuthenticated: true,
      isLoading: false,
      login: vi.fn(),
      logout: vi.fn().mockResolvedValue(undefined),
      user: { uid: 'user-1', name: 'Test User' },
    });

    function LocationEcho() {
      const location = useLocation();
      return <div data-testid="restored-location">{location.pathname + location.search}</div>;
    }

    render(
      <ThemeModeProvider>
        <MemoryRouter initialEntries={['/']}>
          <ProtectedRoutes>
            <LocationEcho />
          </ProtectedRoutes>
        </MemoryRouter>
      </ThemeModeProvider>,
    );

    expect(await screen.findByTestId('restored-location')).toHaveTextContent(
      '/open?reference=AGRKB:101000001310396',
    );
    expect(sessionStorage.getItem('intendedPath')).toBeNull();
  });

  it.each([
    '//evil.example/phish',
    'https://evil.example/phish',
    '/\\evil.example',
    '/api/auth/login',
    '/api/auth/callback?code=1&state=2',
  ])('rejects unsafe intendedPath %s and keeps the user on / while clearing storage', async (unsafePath) => {
    sessionStorage.setItem('intendedPath', unsafePath);
    mockUseAuth.mockReturnValue({
      isAuthenticated: true,
      isLoading: false,
      login: vi.fn(),
      logout: vi.fn().mockResolvedValue(undefined),
      user: { uid: 'user-1', name: 'Test User' },
    });

    function LocationEcho() {
      const location = useLocation();
      return <div data-testid="restored-location">{location.pathname + location.search}</div>;
    }

    render(
      <ThemeModeProvider>
        <MemoryRouter initialEntries={['/']}>
          <ProtectedRoutes>
            <LocationEcho />
          </ProtectedRoutes>
        </MemoryRouter>
      </ThemeModeProvider>,
    );

    expect(await screen.findByTestId('restored-location')).toHaveTextContent('/');
    await waitFor(() => {
      expect(sessionStorage.getItem('intendedPath')).toBeNull();
    });
  });

  it('passes validated return path to login when unauthenticated on a deep link', async () => {
    const login = vi.fn();
    mockUseAuth.mockReturnValue({
      isAuthenticated: false,
      isLoading: false,
      login,
      logout: vi.fn().mockResolvedValue(undefined),
      user: null,
    });

    renderProtectedRoutes('/open?reference=AGRKB:101000001310396');

    await waitFor(() => {
      expect(login).toHaveBeenCalledWith('/open?reference=AGRKB:101000001310396');
    });
    expect(sessionStorage.getItem('intendedPath')).toBe('/open?reference=AGRKB:101000001310396');
    sessionStorage.clear();
  });

  it('still sends a cookie-safe path to login when session storage has a smaller budget', async () => {
    const login = vi.fn();
    mockUseAuth.mockReturnValue({ isAuthenticated: false, isLoading: false, login, user: null });
    window.__APP_RUNTIME_CONFIG__ = { VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS: '4' };
    vi.resetModules();
    try {
      const { ProtectedRoutes: ConfiguredRoutes } = await import('./App');
      render(
        <MemoryRouter initialEntries={['/open']}>
          <ConfiguredRoutes>Protected content</ConfiguredRoutes>
        </MemoryRouter>,
      );
      await waitFor(() => expect(login).toHaveBeenCalledWith('/open'));
      expect(sessionStorage.getItem('intendedPath')).toBeNull();
    } finally {
      delete window.__APP_RUNTIME_CONFIG__;
      vi.resetModules();
    }
  });

  it('preserves and restores a >2048-char reference deep link across login via sessionStorage', async () => {
    const longDeepLink = `/open?${Array.from(
      { length: 75 },
      (_, index) => `reference=AGRKB:${101000001310000 + index}`,
    ).join('&')}`;
    expect(longDeepLink.length).toBeGreaterThan(2048);

    const login = vi.fn();
    mockUseAuth.mockReturnValue({
      isAuthenticated: false,
      isLoading: false,
      login,
      logout: vi.fn().mockResolvedValue(undefined),
      user: null,
    });

    const unauthView = renderProtectedRoutes(longDeepLink);
    await waitFor(() => {
      expect(login).toHaveBeenCalledWith(longDeepLink);
    });
    expect(sessionStorage.getItem('intendedPath')).toBe(longDeepLink);
    unauthView.unmount();

    // After Cognito redirects back to '/', ProtectedRoutes restores the full long deep link.
    mockUseAuth.mockReturnValue({
      isAuthenticated: true,
      isLoading: false,
      login: vi.fn(),
      logout: vi.fn().mockResolvedValue(undefined),
      user: { uid: 'user-1', name: 'Test User' },
    });

    function LocationEcho() {
      const location = useLocation();
      return <div data-testid="restored-location">{location.pathname + location.search}</div>;
    }

    render(
      <ThemeModeProvider>
        <MemoryRouter initialEntries={['/']}>
          <ProtectedRoutes>
            <LocationEcho />
          </ProtectedRoutes>
        </MemoryRouter>
      </ThemeModeProvider>,
    );

    expect(await screen.findByTestId('restored-location')).toHaveTextContent(longDeepLink);
    expect(sessionStorage.getItem('intendedPath')).toBeNull();
  });
});


describe('AppContent page weight and finished-run tab title', () => {
  const setHidden = (hidden: boolean) => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
  };

  beforeEach(() => {
    vi.clearAllMocks();
    queryClient.clear();
    localStorage.clear();
    localStorage.setItem(`changelog:last-seen:user-1`, POPUP_CHANGELOG_ENTRY!.id);
    mockUseAuth.mockReturnValue({
      user: { uid: 'user-1', name: 'Test User' },
      logout: vi.fn().mockResolvedValue(undefined),
      isAuthenticated: true,
    });
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({ batches: [], next_cursor: null, coverage: 'recent_window', window_start: '2026-10-17T00:00:00Z', window_end: '2026-10-17T01:00:00Z' });
      }
      return jsonResponse({});
    });
    document.title = 'AI Curation';
    setHidden(false);
  });

  afterEach(() => {
    queryClient.clear();
    setHidden(false);
    document.title = 'AI Curation';
  });

  it('does not wrap ordinary pages of the full app in the agent metadata provider', async () => {
    window.history.pushState({}, '', '/');
    render(<App />);
    expect(await screen.findByTestId('home-page')).toBeInTheDocument();
    expect(screen.queryByTestId('agent-metadata-provider')).toBeNull();
  });

  it('wraps Agent Studio in the agent metadata provider', async () => {
    renderAppContent('/agent-studio');
    const provider = await screen.findByTestId('agent-metadata-provider');
    expect(provider).toHaveTextContent('Agent Studio');
  });

  it('routes /open deep links to OpenReferencePage without showing the changelog dialog', async () => {
    localStorage.clear();
    renderAppContent('/open?reference=AGRKB:101000001310396');
    const openPage = await screen.findByTestId('open-reference-page');
    expect(openPage).toHaveTextContent('Open?reference=AGRKB:101000001310396');
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  const finishRun = (status: string) => {
    act(() => {
      window.dispatchEvent(new CustomEvent(CHAT_RUN_TERMINAL_EVENT, {
        detail: { sessionId: 'session-1', runKind: 'chat', status, eventStreamVersion: 1 },
      }));
    });
  };

  it('marks the tab title when a run finishes in a hidden tab and restores it on return', async () => {
    renderAppContent('/weaviate/documents');
    expect(await screen.findByText('Documents Page')).toBeInTheDocument();
    setHidden(true);
    finishRun('completed');
    expect(document.title).toBe(`${ANSWER_READY_TITLE_PREFIX}AI Curation`);
    finishRun('completed');
    expect(document.title).toBe(`${ANSWER_READY_TITLE_PREFIX}AI Curation`);
    setHidden(false);
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(document.title).toBe('AI Curation');
  });

  it('leaves the tab title alone for a visible tab or an unfinished run', async () => {
    renderAppContent('/weaviate/documents');
    expect(await screen.findByText('Documents Page')).toBeInTheDocument();
    finishRun('completed');
    expect(document.title).toBe('AI Curation');
    setHidden(true);
    for (const status of ['error', 'review_pending', 'review_exhausted', 'interrupted']) {
      finishRun(status);
      expect(document.title).toBe('AI Curation');
    }
  });
});

describe('AppBar global Feedback button', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    queryClient.clear();
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('changelog:last-seen:user-1', POPUP_CHANGELOG_ENTRY!.id);
    mockUseAuth.mockReturnValue({
      user: { uid: 'user-1', name: 'Test Curator', email: 'curator@example.org' },
      logout: vi.fn().mockResolvedValue(undefined),
      isAuthenticated: true,
    });
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/feedback/submit')) {
        return jsonResponse({
          status: 'success',
          feedback_id: 'fb-1',
          message: 'Feedback submitted successfully.',
        });
      }
      if (url.includes('/api/weaviate/pdf-jobs')) {
        return jsonResponse({ jobs: [] });
      }
      if (url.includes('/api/batches')) {
        return jsonResponse({
          batches: [],
          next_cursor: null,
          coverage: 'recent_window',
          window_start: '2026-10-17T00:00:00Z',
          window_end: '2026-10-17T01:00:00Z',
        });
      }
      return jsonResponse({});
    });
  });

  afterEach(() => {
    queryClient.clear();
  });

  it('uses page-scoped session IDs on non-chat routes even when an active chat session exists in localStorage', async () => {
    const keys = getChatLocalStorageKeys('user-1');
    localStorage.setItem(keys.sessionId, 'unrelated-chat-session-99');

    expect(buildGlobalFeedbackSessionId('user-1', '/curation')).toBe('ui-feedback:/curation');
    expect(buildGlobalFeedbackSessionId('user-1', '/weaviate/add-literature')).toBe(
      'ui-feedback:/weaviate/add-literature',
    );

    renderAppContent('/weaviate/add-literature');
    expect(await screen.findByText('Add Literature Page')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Feedback' }));
    expect(screen.getByRole('dialog', { name: 'Provide Feedback' })).toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText(/enter your detailed feedback here/i), {
      target: { value: 'Duplicate message on Add Literature was unclear.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        '/api/feedback/submit',
        expect.objectContaining({
          method: 'POST',
          body: JSON.stringify({
            session_id: 'ui-feedback:/weaviate/add-literature',
            curator_id: 'curator@example.org',
            feedback_text: 'Duplicate message on Add Literature was unclear.',
            trace_ids: [],
          }),
        }),
      );
    });
  });

  it('attaches the active chat session ID from localStorage on the Chat route (/)', async () => {
    const keys = getChatLocalStorageKeys('user-1');
    localStorage.setItem(keys.sessionId, 'active-chat-session-99');

    expect(buildGlobalFeedbackSessionId('user-1', '/')).toBe('active-chat-session-99');

    renderAppContent('/');
    expect(await screen.findByTestId('home-page')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Feedback' }));
    fireEvent.change(screen.getByPlaceholderText(/enter your detailed feedback here/i), {
      target: { value: 'Reporting a chat issue from Home.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        '/api/feedback/submit',
        expect.objectContaining({
          method: 'POST',
          body: JSON.stringify({
            session_id: 'active-chat-session-99',
            curator_id: 'curator@example.org',
            feedback_text: 'Reporting a chat issue from Home.',
            trace_ids: [],
          }),
        }),
      );
    });
  });

  it('focuses an already-open modeless feedback surface instead of stacking a second dialog', async () => {
    renderAppContent('/');
    expect(await screen.findByTestId('home-page')).toBeInTheDocument();

    const existingSurface = document.createElement('div');
    existingSurface.setAttribute('data-testid', 'modeless-feedback-surface');
    const existingTextarea = document.createElement('textarea');
    existingSurface.appendChild(existingTextarea);
    document.body.appendChild(existingSurface);

    try {
      fireEvent.click(screen.getByRole('button', { name: 'Feedback' }));

      expect(screen.getAllByTestId('modeless-feedback-surface')).toHaveLength(1);
      expect(document.activeElement).toBe(existingTextarea);
    } finally {
      existingSurface.remove();
    }
  });
});
