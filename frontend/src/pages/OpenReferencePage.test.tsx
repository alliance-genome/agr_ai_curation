import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import OpenReferencePage from './OpenReferencePage';

const okJson = (payload: unknown) =>
  new Response(JSON.stringify(payload), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });

function HomeProbe() {
  const location = useLocation();
  const state = location.state as { loadForChatDocument?: { id?: string; filename?: string | null } } | null;
  return (
    <div data-testid="home-probe">
      {JSON.stringify({
        pathname: location.pathname,
        loadForChatDocument: state?.loadForChatDocument ?? null,
      })}
    </div>
  );
}

function AddLiteratureProbe() {
  const location = useLocation();
  return (
    <div data-testid="add-literature-probe">
      {location.pathname + location.search}
    </div>
  );
}

function renderOpenRoute(initialUrl: string) {
  return render(
    <MemoryRouter initialEntries={[initialUrl]}>
      <Routes>
        <Route path="/" element={<HomeProbe />} />
        <Route path="/open" element={<OpenReferencePage />} />
        <Route path="/weaviate/add-literature" element={<AddLiteratureProbe />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('OpenReferencePage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(global.fetch).mockReset();
  });

  it('fast-paths an already-imported single reference directly into Chat via DB-first lookup', async () => {
    vi.mocked(global.fetch).mockResolvedValueOnce(
      okJson({
        found: true,
        reference: 'AGRKB:101000001310396',
        normalized_reference: 'AGRKB:101000001310396',
        document_id: 'doc-ready-1',
        filename: 'fly-paper.pdf',
        title: 'Fly Paper',
        status: 'completed',
      }),
    );

    renderOpenRoute('/open?reference=AGRKB:101000001310396');

    const home = await screen.findByTestId('home-probe');
    expect(JSON.parse(home.textContent || '{}')).toEqual({
      pathname: '/',
      loadForChatDocument: {
        id: 'doc-ready-1',
        filename: 'fly-paper.pdf',
      },
    });
    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(String(vi.mocked(global.fetch).mock.calls[0]?.[0])).toBe(
      '/api/weaviate/documents/lookup-by-reference?reference=AGRKB%3A101000001310396',
    );
  });

  it('routes an unimported single reference to Add Literature pre-populated with that reference', async () => {
    vi.mocked(global.fetch).mockResolvedValueOnce(
      okJson({
        found: false,
        reference: 'PMID:12345678',
        normalized_reference: 'PMID:12345678',
        document_id: null,
        filename: null,
        title: null,
        status: null,
      }),
    );

    renderOpenRoute('/open?reference=PMID:12345678');

    const addLit = await screen.findByTestId('add-literature-probe');
    expect(addLit).toHaveTextContent('/weaviate/add-literature?reference=PMID%3A12345678');
    expect(global.fetch).toHaveBeenCalledTimes(1);
  });

  it('routes multiple references (repeated and comma-separated) directly to Add Literature without single-paper lookup', async () => {
    renderOpenRoute('/open?reference=AGRKB:1,AGRKB:2&reference=PMID:3&reference=agrkb:1');

    const addLit = await screen.findByTestId('add-literature-probe');
    expect(addLit).toHaveTextContent(
      '/weaviate/add-literature?reference=AGRKB%3A1&reference=AGRKB%3A2&reference=PMID%3A3',
    );
    expect(global.fetch).not.toHaveBeenCalled();
  });

  it('redirects cleanly to Add Literature when no valid reference query param is provided', async () => {
    renderOpenRoute('/open?reference=%20,%20');

    const addLit = await screen.findByTestId('add-literature-probe');
    expect(addLit).toHaveTextContent('/weaviate/add-literature');
    await waitFor(() => {
      expect(global.fetch).not.toHaveBeenCalled();
    });
  });

  it('surfaces a retryable error with manual Add Literature link on lookup 500 and opens Chat when retry succeeds', async () => {
    vi.mocked(global.fetch)
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'Lookup service unavailable' }), {
          status: 500,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
      .mockResolvedValueOnce(
        okJson({
          found: true,
          reference: 'AGRKB:101000001310396',
          normalized_reference: 'AGRKB:101000001310396',
          document_id: 'doc-retry-ok',
          filename: 'retried-paper.pdf',
          title: 'Retried Paper',
          status: 'completed',
        }),
      );

    renderOpenRoute('/open?reference=AGRKB:101000001310396');

    expect(await screen.findByRole('alert')).toHaveTextContent('Lookup service unavailable');
    expect(screen.queryByTestId('add-literature-probe')).toBeNull();
    const manualLink = screen.getByRole('link', { name: 'Continue to Add Literature' });
    expect(manualLink).toHaveAttribute(
      'href',
      '/weaviate/add-literature?reference=AGRKB%3A101000001310396',
    );

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

    const home = await screen.findByTestId('home-probe');
    expect(JSON.parse(home.textContent || '{}')).toEqual({
      pathname: '/',
      loadForChatDocument: {
        id: 'doc-retry-ok',
        filename: 'retried-paper.pdf',
      },
    });
    expect(global.fetch).toHaveBeenCalledTimes(2);
  });

  it('surfaces an error instead of auto-navigating when lookup returns found=true without a document_id', async () => {
    vi.mocked(global.fetch).mockResolvedValueOnce(
      okJson({
        found: true,
        reference: 'AGRKB:101000001310396',
        normalized_reference: 'AGRKB:101000001310396',
        document_id: null,
        filename: null,
        title: null,
        status: null,
      }),
    );

    renderOpenRoute('/open?reference=AGRKB:101000001310396');

    expect(await screen.findByRole('alert')).toHaveTextContent(/incomplete document record/i);
    expect(screen.queryByTestId('add-literature-probe')).toBeNull();
    expect(screen.queryByTestId('home-probe')).toBeNull();
    expect(screen.getByRole('link', { name: 'Continue to Add Literature' })).toHaveAttribute(
      'href',
      '/weaviate/add-literature?reference=AGRKB%3A101000001310396',
    );
  });

  it.each([
    ['missing found', { reference: 'AGRKB:101000001310396' }],
    ['non-boolean found', { found: 'true', reference: 'AGRKB:101000001310396' }],
    ['missing reference', { found: false }],
    ['blank reference', { found: false, reference: '   ' }],
  ])(
    'surfaces a retryable error instead of redirecting to Add Literature on malformed lookup response (%s)',
    async (_label, malformedPayload) => {
      vi.mocked(global.fetch)
        .mockResolvedValueOnce(okJson(malformedPayload))
        .mockResolvedValueOnce(
          okJson({
            found: false,
            reference: 'AGRKB:101000001310396',
            normalized_reference: 'AGRKB:101000001310396',
            document_id: null,
            filename: null,
            title: null,
            status: null,
          }),
        );

      renderOpenRoute('/open?reference=AGRKB:101000001310396');

      expect(await screen.findByRole('alert')).toHaveTextContent(/invalid response/i);
      expect(screen.queryByTestId('add-literature-probe')).toBeNull();
      expect(screen.queryByTestId('home-probe')).toBeNull();
      expect(screen.getByRole('link', { name: 'Continue to Add Literature' })).toHaveAttribute(
        'href',
        '/weaviate/add-literature?reference=AGRKB%3A101000001310396',
      );

      fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

      const addLit = await screen.findByTestId('add-literature-probe');
      expect(addLit).toHaveTextContent(
        '/weaviate/add-literature?reference=AGRKB%3A101000001310396',
      );
      expect(global.fetch).toHaveBeenCalledTimes(2);
    },
  );

  it('does not render an error or navigate to Add Literature when lookup receives 401 AuthenticationError', async () => {
    vi.mocked(global.fetch).mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: 'Unauthorized' }), {
        status: 401,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    renderOpenRoute('/open?reference=AGRKB:101000001310396');

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByTestId('add-literature-probe')).toBeNull();
    expect(screen.queryByTestId('home-probe')).toBeNull();
  });
});
