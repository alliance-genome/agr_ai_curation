import { act } from 'react';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor, within } from '../../test/test-utils';
import { render, userEvent } from '../../test/test-utils';
import fileListingFixture from '@/test/fixtures/supplements/file_listing.json';
import { uploadPdfDocument } from '@/features/documents/pdfUploadFlow';
import { WAITING_FOR_SUPPLEMENTS_STAGE } from '@/features/documents/supplementProgress';
import { resetPausedSupplementAutoResumeState } from '@/features/documents/pausedSupplementAutoResume';
import { emitGlobalToast } from '@/lib/globalNotifications';
import supplementWaitMetadataFixture from '@/test/fixtures/supplements/supplement_wait_metadata.json';
import { formatSupplementWaitEndTime } from '../../components/weaviate/paperFileReasonText';
import AddLiteraturePage from './AddLiteraturePage';

const mockNavigate = vi.fn();

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

vi.mock('@/features/documents/pdfUploadFlow', () => ({
  validatePdfSelection: vi.fn((files: File[]) => ({
    ok: files.length > 0 && files.every((file) => file.type === 'application/pdf' || file.name.endsWith('.pdf')),
    files,
    error: files.length > 0 ? undefined : 'Please select a PDF file to upload.',
  })),
  uploadPdfDocument: vi.fn(),
}));

vi.mock('@/lib/globalNotifications', () => ({
  emitGlobalToast: vi.fn(),
}));

const okJson = (payload: unknown) => new Response(JSON.stringify(payload), {
  status: 200,
  headers: { 'Content-Type': 'application/json' },
});

const emptyPdfJobsResponse = {
  jobs: [],
  pagination: { total: 0, limit: 50, offset: 0 },
};

const SOURCE_MD5 = ['000c0dd769dd7326', '8e3c752102337c96'].join('');

const defaultProviderConfiguration = {
  provider: 'abc_literature',
  import_enabled: true,
  presentation: {
    display_label: 'ABC Literature',
    identifier_help_label: 'Use configured literature identifiers.',
    identifier_examples: ['SOURCE:123', 'SOURCE:456'],
  },
};

const defaultImportResponse = {
  imported_count: 1,
  results: [
    {
      identifier: 'PMID:23970418',
      normalized_identifier: 'PMID:23970418',
      status: 'imported',
      message: 'Import queued for background processing.',
      document_id: 'doc-api-1',
      job_id: 'job-api-1',
      filename: 'paper-from-api.pdf',
      source_provenance: {
        provider: 'abc_literature',
        viewer_mode: 'local_pdf',
        pdf_artifact_id: '4040596',
        converted_artifact_id: '4672234',
        source_md5: SOURCE_MD5,
      },
    },
  ],
};

class MockEventSource {
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(public readonly url: string) {
    mockEventSources.push(this);
  }

  close = vi.fn();
}

const mockEventSources: MockEventSource[] = [];

const stubRoutedFetch = (
  identifierResponses: Array<unknown | Response | Promise<Response>> = [defaultImportResponse],
  providerConfiguration: unknown = defaultProviderConfiguration,
  pdfJobsResponse: unknown = emptyPdfJobsResponse,
  fileListingHandler?: (
    identifier: string,
    init?: RequestInit,
  ) => unknown | Response | Promise<Response>,
) => {
  const responses = [...identifierResponses];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/api/weaviate/documents/source-provider')) {
      if (providerConfiguration instanceof Response) {
        return providerConfiguration;
      }
      return okJson(providerConfiguration);
    }
    if (url.includes('/api/weaviate/pdf-jobs')) {
      return okJson(pdfJobsResponse);
    }
    if (url.startsWith('/api/weaviate/document-sources/files')) {
      if (!fileListingHandler) {
        throw new Error(`Unexpected file listing request: ${url}`);
      }
      const parsed = new URL(url, 'http://localhost');
      const requestedIdentifier = parsed.searchParams.get('identifier') ?? '';
      const listingResponse = await fileListingHandler(requestedIdentifier, init);
      if (listingResponse instanceof Response) {
        return listingResponse;
      }
      return okJson(listingResponse);
    }

    const nextResponse = responses.length > 0 ? responses.shift() : defaultImportResponse;
    const resolvedResponse = await nextResponse;
    if (resolvedResponse instanceof Response) {
      return resolvedResponse;
    }
    return okJson(resolvedResponse);
  }));
};

describe('AddLiteraturePage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockEventSources.length = 0;
    localStorage.clear();
    resetPausedSupplementAutoResumeState();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    vi.mocked(uploadPdfDocument).mockResolvedValue('mock-doc-uploaded');
    vi.stubGlobal('EventSource', MockEventSource);
    window.history.pushState({}, '', '/weaviate/add-literature');
    stubRoutedFetch();
  });

  it('renders streamlined 2-column Add Literature intake with prominent left-column mode tabs and empty results table', () => {
    render(<AddLiteraturePage />);

    // Oversized duplicate headings and decorative Library intake chip are removed
    expect(screen.queryByRole('heading', { name: 'Add Literature' })).not.toBeInTheDocument();
    expect(screen.queryByText('Library intake')).not.toBeInTheDocument();
    expect(screen.queryByText('Add Publication by Identifiers')).not.toBeInTheDocument();

    const inputColumn = screen.getByTestId('add-literature-input-column');
    const resultsColumn = screen.getByTestId('add-literature-results-column');

    const byIdentifiersTab = within(inputColumn).getByRole('tab', { name: /By Identifiers/i });
    const uploadPdfsTab = within(inputColumn).getByRole('tab', { name: /Upload PDFs/i });
    expect(byIdentifiersTab).toHaveAttribute('aria-selected', 'true');
    expect(uploadPdfsTab).toBeInTheDocument();

    expect(within(inputColumn).getByRole('button', { name: 'Resolve' })).toBeDisabled();
    expect(within(inputColumn).getByRole('button', { name: 'Resolve and Import' })).toBeDisabled();

    expect(within(resultsColumn).getByRole('heading', { name: 'Identifier Results' })).toBeInTheDocument();
    expect(within(resultsColumn).getByRole('table', { name: 'Literature import results' })).toBeInTheDocument();
    expect(within(resultsColumn).getByText('No import results yet.')).toBeInTheDocument();
    expect(within(resultsColumn).getByText('PDF Jobs')).toBeInTheDocument();
    expect(screen.queryByText(/Successful source retrievals/i)).not.toBeInTheDocument();
    expect(screen.queryByText('Review states')).not.toBeInTheDocument();
  });

  it('renders identifier help and examples owned by provider presentation', async () => {
    render(<AddLiteraturePage />);

    await screen.findByText('Use configured literature identifiers.');
    const input = screen.getByLabelText('Source identifiers');
    expect(input).toHaveAttribute('placeholder', 'SOURCE:123\nSOURCE:456');
    expect(input).toHaveAccessibleDescription('Use configured literature identifiers.');
    expect(screen.queryByText(/PMID|PubMed|AGRKB|ABC identifiers/)).not.toBeInTheDocument();
  });

  it('renders honest generic guidance when no identifier provider is configured', async () => {
    stubRoutedFetch([defaultImportResponse], {
      provider: null,
      import_enabled: false,
      presentation: null,
    });
    render(<AddLiteraturePage />);

    expect(await screen.findByText(
      'Identifier guidance is not configured for the current document source; use commas or new lines to separate values.',
    )).toBeInTheDocument();
    expect(screen.getByLabelText('Source identifiers')).not.toHaveAttribute('placeholder');
    expect(screen.queryByText(/PMID|PubMed|AGRKB|ABC identifiers/)).not.toBeInTheDocument();
  });

  it('distinguishes a provider-guidance request failure from unconfigured guidance', async () => {
    stubRoutedFetch([defaultImportResponse], new Response(null, { status: 500 }));
    render(<AddLiteraturePage />);

    expect(await screen.findByText(
      'Identifier guidance could not be loaded. Try refreshing the page.',
    )).toBeInTheDocument();
    expect(screen.queryByText(
      'Identifier guidance is not configured for the current document source; use commas or new lines to separate values.',
    )).not.toBeInTheDocument();
  });

  it('uses shared job-window, result-limit, and fallback-poll configuration', async () => {
    const setIntervalSpy = vi.spyOn(window, 'setInterval');
    render(<AddLiteraturePage />);

    await act(async () => undefined);
    expect(fetch).toHaveBeenCalledWith(
      '/api/weaviate/pdf-jobs?window_days=7&limit=50',
      expect.objectContaining({ credentials: 'include' }),
    );
    expect(mockEventSources[0]?.url).toBe(
      '/api/weaviate/pdf-jobs/stream?window_days=7&limit=50',
    );

    act(() => mockEventSources[0]?.onerror?.());
    expect(setIntervalSpy).toHaveBeenCalledWith(expect.any(Function), 5000);
    setIntervalSpy.mockRestore();
  });

  it('resolves identifiers through the dry-run backend endpoint', async () => {
    const user = userEvent.setup();
    stubRoutedFetch([{
      imported_count: 0,
      results: [
        {
          identifier: 'PMID:23970418',
          normalized_identifier: 'PMID:23970418',
          status: 'resolved',
          message: 'Ready to import.',
          filename: 'FBrf0223182.pdf',
          source_provenance: {
            provider: 'abc_literature',
            viewer_mode: 'local_pdf',
            pdf_artifact_id: '4040596',
            converted_artifact_id: '4672234',
            source_md5: SOURCE_MD5,
          },
        },
      ],
    }]);
    render(<AddLiteraturePage />);

    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:23970418' } });
    await user.click(screen.getByRole('button', { name: 'Resolve' }));

    expect(await screen.findByText('Ready to import.')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(
      'Resolved 1 of 1 identifier. Review Identifier Results; no imports were started.',
    );
    expect(screen.getByText('Resolved')).toBeInTheDocument();
    expect(screen.getByText('FBrf0223182.pdf')).toBeInTheDocument();
    expect(screen.getByText('PDF 4040596 / MD 4672234')).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith('/api/weaviate/documents/resolve/source-identifiers', expect.objectContaining({
      method: 'POST',
      credentials: 'include',
      body: JSON.stringify({ identifiers: 'PMID:23970418' }),
    }));
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it('opens a finished paper in chat straight from PDF Jobs', async () => {
    const now = '2026-10-02T00:00:00.000Z';
    stubRoutedFetch([defaultImportResponse], defaultProviderConfiguration, {
      jobs: [
        {
          job_id: 'job-done',
          document_id: 'doc-done',
          user_id: 1,
          filename: 'finished-paper.pdf',
          status: 'completed',
          current_stage: 'completed',
          progress_percentage: 100,
          message: 'Processing completed',
          cancel_requested: false,
          created_at: now,
          updated_at: now,
          completed_at: now,
        },
      ],
      pagination: { total: 1, limit: 50, offset: 0 },
    });
    render(<AddLiteraturePage />);

    fireEvent.click(await screen.findByRole('button', { name: 'Load for chat' }));

    expect(screen.getByRole('button', { name: 'Load for curation' })).toBeInTheDocument();
    expect(mockNavigate).toHaveBeenCalledWith('/', {
      state: {
        loadForChatDocument: {
          id: 'doc-done',
          filename: 'finished-paper.pdf',
        },
      },
    });
  });

  it('places identifier results before background PDF jobs without moving focus', () => {
    render(<AddLiteraturePage />);

    const resultsHeading = screen.getByRole('heading', { name: 'Identifier Results' });
    const jobsHeading = screen.getByRole('heading', { name: 'PDF Jobs' });
    expect(resultsHeading.compareDocumentPosition(jobsHeading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(document.activeElement).not.toBe(resultsHeading);
  });

  it('labels provider source-only results without implying converted Markdown is pending', async () => {
    const user = userEvent.setup();
    stubRoutedFetch([{
      imported_count: 0,
      results: [
        {
          identifier: 'PMID:23970418',
          normalized_identifier: 'PMID:23970418',
          status: 'resolved',
          message: 'Ready to import with source PDF.',
          filename: 'source-only.pdf',
          source_provenance: {
            provider: 'abc_literature',
            viewer_mode: 'local_pdf',
            pdf_artifact_id: '4040596',
            source_md5: SOURCE_MD5,
          },
        },
      ],
    }]);
    render(<AddLiteraturePage />);

    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:23970418' } });
    await user.click(screen.getByRole('button', { name: 'Resolve' }));

    expect(await screen.findByText('PDF 4040596 / MD not available')).toBeInTheDocument();
    expect(screen.queryByText('PDF 4040596 / MD pending')).not.toBeInTheDocument();
  });

  it('clears stale dry-run results when identifiers change before import', async () => {
    const user = userEvent.setup();
    stubRoutedFetch([
      {
        imported_count: 0,
        results: [
          {
            identifier: 'PMID:23970418',
            normalized_identifier: 'PMID:23970418',
            status: 'resolved',
            message: 'Ready to import.',
            filename: 'first-paper.pdf',
            source_provenance: {
              provider: 'abc_literature',
              viewer_mode: 'local_pdf',
              pdf_artifact_id: '4040596',
              source_md5: SOURCE_MD5,
            },
          },
        ],
      },
      {
        imported_count: 1,
        results: [
          {
            identifier: 'PMID:1',
            normalized_identifier: 'PMID:1',
            status: 'imported',
            message: 'Import queued for background processing.',
            document_id: 'doc-new',
            job_id: 'job-new',
            filename: 'new-paper.pdf',
            source_provenance: {
              provider: 'abc_literature',
              viewer_mode: 'local_pdf',
              pdf_artifact_id: 'pdf-new',
              source_md5: 'source-md5-new',
            },
          },
        ],
      },
    ]);
    render(<AddLiteraturePage />);

    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:23970418' } });
    await user.click(screen.getByRole('button', { name: 'Resolve' }));
    expect(await screen.findByText('first-paper.pdf')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:1' } });

    expect(screen.queryByText('first-paper.pdf')).not.toBeInTheDocument();
    expect(screen.getByText('No import results yet.')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));

    expect(await screen.findByText('new-paper.pdf')).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith('/api/weaviate/documents/import/source-identifiers', expect.objectContaining({
      body: JSON.stringify({ identifiers: 'PMID:1' }),
    }));
  });

  it('ignores in-flight resolve results after identifiers change', async () => {
    const user = userEvent.setup();
    let resolveFetch: ((response: Response) => void) | undefined;
    stubRoutedFetch([new Promise<Response>((resolve) => {
      resolveFetch = resolve;
    })]);
    render(<AddLiteraturePage />);

    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:23970418' } });
    await user.click(screen.getByRole('button', { name: 'Resolve' }));

    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:1' } });

    await act(async () => {
      resolveFetch?.(okJson({
        imported_count: 0,
        results: [
          {
            identifier: 'PMID:23970418',
            normalized_identifier: 'PMID:23970418',
            status: 'resolved',
            message: 'Ready to import.',
            filename: 'stale-paper.pdf',
            source_provenance: {
              provider: 'abc_literature',
              viewer_mode: 'local_pdf',
              pdf_artifact_id: 'stale-pdf',
              source_md5: 'stale-md5',
            },
          },
        ],
      }));
    });

    expect(screen.queryByText('stale-paper.pdf')).not.toBeInTheDocument();
    expect(screen.getByText('No import results yet.')).toBeInTheDocument();
  });

  it('keeps upload results when an older identifier request resolves later', async () => {
    const user = userEvent.setup();
    let resolveFetch: ((response: Response) => void) | undefined;
    stubRoutedFetch([new Promise<Response>((resolve) => {
      resolveFetch = resolve;
    })]);
    render(<AddLiteraturePage />);

    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:23970418' } });
    await user.click(screen.getByRole('button', { name: 'Resolve' }));
    await user.click(screen.getByRole('tab', { name: /Upload PDFs/i }));

    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const pdf = new File(['mock pdf'], 'uploaded-after-resolve.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [pdf] } });
    expect(await screen.findByText('Queued 1 PDF for background processing.')).toBeInTheDocument();

    await act(async () => {
      resolveFetch?.(okJson({
        imported_count: 0,
        results: [
          {
            identifier: 'PMID:23970418',
            normalized_identifier: 'PMID:23970418',
            status: 'resolved',
            message: 'Ready to import.',
            filename: 'late-identifier-result.pdf',
            source_provenance: {
              provider: 'abc_literature',
              viewer_mode: 'local_pdf',
              pdf_artifact_id: 'late-pdf',
              source_md5: 'late-md5',
            },
          },
        ],
      }));
    });

    expect(screen.getAllByText('uploaded-after-resolve.pdf')).toHaveLength(2);
    expect(screen.queryByText('late-identifier-result.pdf')).not.toBeInTheDocument();
  });

  it('keeps newer identifier results when an older upload completes later', async () => {
    const user = userEvent.setup();
    let resolveUpload: ((documentId: string) => void) | undefined;
    vi.mocked(uploadPdfDocument).mockImplementationOnce(() => new Promise<string>((resolve) => {
      resolveUpload = resolve;
    }));
    render(<AddLiteraturePage />);

    await user.click(screen.getByRole('tab', { name: /Upload PDFs/i }));

    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const pdf = new File(['mock pdf'], 'late-upload.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [pdf] } });

    await user.click(screen.getByRole('tab', { name: /Identifiers/i }));
    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:23970418' } });
    await user.click(screen.getByRole('button', { name: 'Resolve' }));
    expect(await screen.findByText('paper-from-api.pdf')).toBeInTheDocument();
    const pdfJobsCallsBeforeUploadCompletion = vi.mocked(fetch).mock.calls.filter(
      ([input]) => String(input).includes('/api/weaviate/pdf-jobs'),
    ).length;

    await act(async () => {
      resolveUpload?.('late-upload-document');
    });

    expect(screen.getByText('paper-from-api.pdf')).toBeInTheDocument();
    expect(screen.queryByText('late-upload.pdf')).not.toBeInTheDocument();
    expect(emitGlobalToast).toHaveBeenCalledWith(expect.objectContaining({
      message: 'Your PDFs are processing in the background. You can safely navigate away.',
    }));
    expect(vi.mocked(fetch).mock.calls.filter(
      ([input]) => String(input).includes('/api/weaviate/pdf-jobs'),
    )).toHaveLength(pdfJobsCallsBeforeUploadCompletion + 1);
  });

  it('keeps an in-flight valid upload current after rejecting a newer invalid selection', async () => {
    const user = userEvent.setup();
    let resolveUpload: ((documentId: string) => void) | undefined;
    vi.mocked(uploadPdfDocument).mockImplementationOnce(() => new Promise<string>((resolve) => {
      resolveUpload = resolve;
    }));
    render(<AddLiteraturePage />);

    await user.click(screen.getByRole('tab', { name: /Upload PDFs/i }));

    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const pdf = new File(['mock pdf'], 'valid-upload.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [pdf] } });

    const invalidFile = new File(['plain text'], 'not-a-pdf.txt', { type: 'text/plain' });
    fireEvent.change(fileInput, { target: { files: [invalidFile] } });
    expect(await screen.findByText('Please select PDF files only.')).toBeInTheDocument();

    await act(async () => {
      resolveUpload?.('valid-upload-document');
    });

    expect(await screen.findByText('Queued 1 PDF for background processing.')).toBeInTheDocument();
    expect(screen.getAllByText('valid-upload.pdf')).toHaveLength(2);
  });

  it('imports identifiers through the durable import endpoint', async () => {
    const user = userEvent.setup();
    render(<AddLiteraturePage />);

    fireEvent.change(screen.getByLabelText('Source identifiers'), {
      target: { value: 'PMID:23970418\nAGRKB:101000000055784' },
    });
    await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));

    expect(await screen.findByText('paper-from-api.pdf')).toBeInTheDocument();
    expect(screen.getByText('Job job-api-1')).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith('/api/weaviate/documents/import/source-identifiers', expect.objectContaining({
      method: 'POST',
      credentials: 'include',
      body: JSON.stringify({ identifiers: 'PMID:23970418\nAGRKB:101000000055784' }),
    }));
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it('maps backend namespaced error codes to production status chips', async () => {
    const user = userEvent.setup();
    stubRoutedFetch([{
      imported_count: 0,
      results: [
        {
          identifier: 'PMID:1',
          normalized_identifier: 'PMID:1',
          status: 'error',
          error_code: 'document_source_access_denied',
          message: 'No source PDF is accessible to this curator.',
        },
        {
          identifier: 'PMID:2',
          normalized_identifier: 'PMID:2',
          status: 'error',
          error_code: 'document_source_unavailable',
          message: 'Document-source lookup is unavailable.',
        },
        {
          identifier: 'PMID:7',
          normalized_identifier: 'PMID:7',
          status: 'error',
          error_code: 'document_source_import_unavailable',
          message: 'Document-source import is unavailable.',
        },
        {
          identifier: 'PMID:3',
          normalized_identifier: 'PMID:3',
          status: 'error',
          error_code: 'document_source_conversion_running',
          message: 'Converted Markdown is not available yet.',
        },
        {
          identifier: 'PMID:4',
          normalized_identifier: 'PMID:4',
          status: 'error',
          error_code: 'document_source_no_source_artifact',
          message: 'No source PDF artifact is available.',
        },
        {
          identifier: 'PMID:5',
          normalized_identifier: 'PMID:5',
          status: 'error',
          error_code: 'document_source_ambiguous_match',
          message: 'Multiple source PDFs require curator selection.',
        },
        {
          identifier: 'PMID:6',
          normalized_identifier: 'PMID:6',
          status: 'error',
          error_code: 'document_source_conversion_failed',
          message: 'Provider conversion failed.',
        },
      ],
    }]);
    render(<AddLiteraturePage />);

    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:1\nPMID:2\nPMID:3' } });
    await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));

    expect(await screen.findByText('No source PDF is accessible to this curator.')).toBeInTheDocument();
    expect(screen.getByText('Access denied')).toBeInTheDocument();
    expect(screen.getAllByText('Provider unavailable')).toHaveLength(2);
    expect(screen.getByText('Conversion running')).toBeInTheDocument();
    expect(screen.getByText('No source PDF')).toBeInTheDocument();
    expect(screen.getByText('Needs selection')).toBeInTheDocument();
    expect(screen.getByText('Conversion failed')).toBeInTheDocument();
  });

  it('uploads selected PDFs from Add Literature into the shared results table', async () => {
    const user = userEvent.setup();
    render(<AddLiteraturePage />);

    await user.click(screen.getByRole('tab', { name: /Upload PDFs/i }));

    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const pdf = new File(['mock pdf'], 'paper.pdf', { type: 'application/pdf' });

    fireEvent.change(fileInput, { target: { files: [pdf] } });

    expect(await screen.findByText('Queued 1 PDF for background processing.')).toBeInTheDocument();
    expect(uploadPdfDocument).toHaveBeenCalledWith(pdf);
    expect(screen.getAllByText('paper.pdf')).toHaveLength(2);
    expect(screen.getByText('Queued upload')).toBeInTheDocument();
    expect(screen.getByText('PDF uploaded PDF / MD pending')).toBeInTheDocument();
    expect(screen.queryByText('No source md5 match')).not.toBeInTheDocument();
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it('shows failed PDF uploads in the shared results without an existing document label', async () => {
    const user = userEvent.setup();
    vi.mocked(uploadPdfDocument).mockRejectedValueOnce(new Error('Upload failed hard'));
    render(<AddLiteraturePage />);

    await user.click(screen.getByRole('tab', { name: /Upload PDFs/i }));

    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const pdf = new File(['mock pdf'], 'bad-paper.pdf', { type: 'application/pdf' });

    fireEvent.change(fileInput, { target: { files: [pdf] } });

    expect(await screen.findByText('Upload failed hard')).toBeInTheDocument();
    expect(screen.getByText('bad-paper.pdf')).toBeInTheDocument();
    expect(screen.getByText('Not queued')).toBeInTheDocument();
    expect(screen.queryByText('Existing document')).not.toBeInTheDocument();
  });

  it('returns a PDF-backed row to the Library inventory', async () => {
    const user = userEvent.setup();
    render(<AddLiteraturePage />);

    fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:23970418' } });
    await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));
    await user.click(await screen.findByRole('button', { name: 'View paper-from-api.pdf in Library' }));

    expect(mockNavigate).toHaveBeenCalledWith('/weaviate/documents');
  });

  it('passes configured provider presentation labels to PdfJobsPanel and updates supplement metadata from SSE', async () => {
    const now = '2026-11-24T15:00:00.000Z';
    const initialJob = {
      job_id: 'job-supp-wait',
      document_id: 'doc-supp-1',
      user_id: 1,
      filename: 'paper-with-supplements.pdf',
      status: 'running',
      current_stage: WAITING_FOR_SUPPLEMENTS_STAGE,
      progress_percentage: 0,
      message: 'Main paper ready. Waiting for EXS to convert 1 supplement; you can use the paper and leave this page.',
      cancel_requested: false,
      metadata: supplementWaitMetadataFixture.mixed_waiting,
      created_at: now,
      updated_at: now,
      completed_at: null,
    };
    stubRoutedFetch(
      [defaultImportResponse],
      {
        provider: 'example_source',
        import_enabled: true,
        presentation: {
          display_label: 'Example Source',
          short_label: 'EXS',
          identifier_help_label: 'Use Example Source identifiers.',
          identifier_examples: ['EXS:123'],
        },
      },
      {
        jobs: [initialJob],
        pagination: { total: 1, limit: 50, offset: 0 },
      },
    );

    render(<AddLiteraturePage />);

    const expectedTime = formatSupplementWaitEndTime(
      supplementWaitMetadataFixture.mixed_waiting.supplement_wait_ends_at,
    );
    expect(await screen.findByText(`EXS has until ${expectedTime} to convert them.`)).toBeInTheDocument();
    expect(screen.getByText('Waiting for EXS')).toBeInTheDocument();
    expect(screen.getByText('Converted_S1.xlsx')).toBeInTheDocument();
    expect(screen.getByText('Waiting to be added')).toBeInTheDocument();
    expect(screen.queryByText(/ABC/)).not.toBeInTheDocument();

    // Verify metadata-only SSE updates re-render supplement entries even when updated_at matches.
    act(() => {
      mockEventSources[0]?.onmessage?.(
        new MessageEvent('message', {
          data: JSON.stringify({
            jobs: [
              {
                ...initialJob,
                metadata: {
                  ...supplementWaitMetadataFixture.mixed_waiting,
                  supplements: [
                    {
                      ...supplementWaitMetadataFixture.mixed_waiting.supplements[0],
                      state: 'added',
                      file_id: '22222222-2222-2222-2222-222222222223',
                    },
                    supplementWaitMetadataFixture.mixed_waiting.supplements[1],
                  ],
                },
              },
            ],
          }),
        }),
      );
    });

    expect(screen.getByText('Added')).toBeInTheDocument();
  });

  describe('per-paper supplement selection (ALL-1746)', () => {
    const allianceProviderConfig = {
      provider: 'abc_literature',
      import_enabled: true,
      presentation: {
        display_label: 'ABC Literature',
        short_label: 'ABC',
        identifier_help_label: 'Use configured literature identifiers.',
        identifier_examples: ['SOURCE:123', 'SOURCE:456'],
      },
    };

    const nonAbcProviderConfig = {
      provider: 'genome_archive',
      import_enabled: true,
      presentation: {
        display_label: 'Genome Archive',
        short_label: 'GA',
        identifier_help_label: 'Use Genome Archive identifiers.',
        identifier_examples: ['GA:123'],
      },
    };

    const buildIdentifierListingFromFixture = () => ({
      ...fileListingFixture,
      files: [
        {
          ...fileListingFixture.files[0],
          in_this_paper: false,
          converted_text_id: null,
          converted_md5: null,
          tickable: true,
          not_tickable_reason: null,
          check: { ...fileListingFixture.files[0]!.check, status: 'not_checked' },
        },
        fileListingFixture.files[1],
        fileListingFixture.files[2],
        {
          ...fileListingFixture.files[3],
          tickable: true,
          not_tickable_reason: null,
          last_provider_observation: null,
        },
        fileListingFixture.files[4],
        fileListingFixture.files[5],
      ],
    });

    const resolvedRow = (
      identifier: string,
      filename: string,
      normalizedIdentifier: string = identifier,
    ) => ({
      identifier,
      normalized_identifier: normalizedIdentifier,
      status: 'resolved',
      message: 'Ready to import.',
      filename,
      source_provenance: {
        provider: 'abc_literature',
        viewer_mode: 'local_pdf',
        pdf_artifact_id: '4040596',
        converted_artifact_id: '4672234',
        source_md5: SOURCE_MD5,
      },
    });

    it('keeps file listing strictly lazy on Resolve and lists only the clicked paper with caching', async () => {
      const user = userEvent.setup();
      const listedIdentifiers: string[] = [];
      stubRoutedFetch(
        [{
          imported_count: 0,
          results: [
            resolvedRow('PMID:101', 'paper-101.pdf'),
            resolvedRow('PMID:202', 'paper-202.pdf'),
          ],
        }],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        (identifier) => {
          listedIdentifiers.push(identifier);
          return buildIdentifierListingFromFixture();
        },
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:101\nPMID:202' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));

      await screen.findByText('paper-101.pdf');
      expect(listedIdentifiers).toEqual([]);
      expect(screen.queryByRole('button', { name: /list all/i })).not.toBeInTheDocument();

      const chooseButtons = screen.getAllByRole('button', { name: /^Choose supplements for / });
      expect(chooseButtons).toHaveLength(2);
      const firstChooseButton = screen.getByRole('button', { name: 'Choose supplements for PMID:101' });
      expect(firstChooseButton).toHaveTextContent('Choose supplements');
      expect(firstChooseButton).toHaveAttribute('aria-expanded', 'false');
      expect(firstChooseButton).toHaveAttribute('aria-controls');

      await user.click(firstChooseButton);

      const fileList = await screen.findByRole('list', { name: 'Files for PMID:101' });
      expect(listedIdentifiers).toEqual(['PMID:101']);
      expect(firstChooseButton).toHaveAttribute('aria-expanded', 'true');
      const controlledPanelId = firstChooseButton.getAttribute('aria-controls');
      expect(controlledPanelId).toBeTruthy();
      expect(document.getElementById(controlledPanelId!)).toContainElement(fileList);

      // Main paper is checked and disabled with N2
      const mainCheckbox = within(fileList).getByRole('checkbox', { name: 'Made_up_main' });
      expect(mainCheckbox).toBeChecked();
      expect(mainCheckbox).toBeDisabled();
      expect(within(fileList).getByText('Main paper (always imported)')).toBeInTheDocument();

      // Converted tickable supplement (Card 8 + few-characters note)
      const convertedCheckbox = within(fileList).getByRole('checkbox', { name: 'Made_up_S20' });
      expect(convertedCheckbox).not.toBeChecked();
      expect(convertedCheckbox).toBeEnabled();
      expect(within(fileList).getByText('Converted by ABC Literature; not added to this paper')).toBeInTheDocument();
      expect(within(fileList).getByText('Little text: about 120 characters')).toBeInTheDocument();

      // Unconverted tickable supplement (N3) wired via aria-describedby
      const unconvertedCheckbox = within(fileList).getByRole('checkbox', { name: 'Made_up_S40' });
      expect(unconvertedCheckbox).not.toBeChecked();
      expect(unconvertedCheckbox).toBeEnabled();
      const n3Description = within(fileList).getByText(
        'Not converted by ABC Literature yet. If you choose it, the import asks ABC Literature to convert it; the main paper does not wait for it.',
      );
      expect(n3Description).toBeInTheDocument();
      expect(unconvertedCheckbox).toHaveAccessibleDescription(
        'Not converted by ABC Literature yet. If you choose it, the import asks ABC Literature to convert it; the main paper does not wait for it.',
      );

      // Non-tickable supplements have no checkboxes and show Card 8 reason texts
      expect(within(fileList).getAllByRole('checkbox')).toHaveLength(3);
      expect(within(fileList).getByText('Made_up_S30')).toBeInTheDocument();
      expect(within(fileList).getByText('A table in its converted text has rows that do not match its header')).toBeInTheDocument();
      expect(within(fileList).getByText('Made_up_S50')).toBeInTheDocument();
      expect(within(fileList).getByText('Large data file. Files like this are not read.')).toBeInTheDocument();
      expect(within(fileList).getByText('Made_up_S60')).toBeInTheDocument();
      expect(within(fileList).getByText('File type not supported')).toBeInTheDocument();

      // Counts (Card 8)
      expect(screen.getByText('2 more files in ABC Literature are not listed because you cannot open them.')).toBeInTheDocument();
      expect(screen.getByText('1 further copy of a listed file is not listed again.')).toBeInTheDocument();

      // Collapsing and re-expanding uses cached listing without re-fetching
      await user.click(firstChooseButton);
      expect(screen.queryByRole('list', { name: 'Files for PMID:101' })).not.toBeInTheDocument();
      await user.click(firstChooseButton);
      expect(screen.getByRole('list', { name: 'Files for PMID:101' })).toBeInTheDocument();
      expect(listedIdentifiers).toEqual(['PMID:101']);
    });

    it('updates the Import button with N4 counts and posts exact I6 supplement fields without extra keys', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [resolvedRow('PMID:101', 'paper-101.pdf')],
          },
          defaultImportResponse,
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        () => buildIdentifierListingFromFixture(),
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:101' } });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));

      const convertedCheckbox = await screen.findByRole('checkbox', { name: 'Made_up_S20' });
      const unconvertedCheckbox = screen.getByRole('checkbox', { name: 'Made_up_S40' });

      expect(screen.getByRole('button', { name: 'Resolve and Import' })).toBeInTheDocument();

      await user.click(convertedCheckbox);
      expect(screen.getByRole('button', { name: 'Import with 1 supplement' })).toBeInTheDocument();

      await user.click(unconvertedCheckbox);
      const importTwoButton = screen.getByRole('button', { name: 'Import with 2 supplements' });
      expect(importTwoButton).toBeInTheDocument();

      await user.click(importTwoButton);
      await screen.findByText('paper-from-api.pdf');

      const importCall = vi.mocked(fetch).mock.calls.find(
        ([input]) => String(input) === '/api/weaviate/documents/import/source-identifiers',
      );
      expect(importCall).toBeDefined();
      const body = JSON.parse((importCall?.[1] as { body: string }).body) as {
        identifiers: string;
        supplements: Array<Record<string, unknown>>;
      };
      expect(body).toEqual({
        identifiers: 'PMID:101',
        supplements: [
          {
            identifier: 'PMID:101',
            provider_file_id: '20',
            md5: 'original-md5-20',
            converted_md5: 'converted-md5-20',
          },
          {
            identifier: 'PMID:101',
            provider_file_id: '40',
            md5: 'original-md5-40',
            converted_md5: null,
          },
        ],
      });
      for (const item of body.supplements) {
        expect(Object.keys(item).sort()).toEqual(['converted_md5', 'identifier', 'md5', 'provider_file_id']);
        expect('display_name' in item).toBe(false);
      }
    });

    it('renders Card 8 and N5 Library link for duplicate rows and paper_already_in_library listings even when collapsed', async () => {
      const user = userEvent.setup();
      let resolveRacedListing: ((payload: unknown) => void) | undefined;
      stubRoutedFetch(
        [{
          imported_count: 0,
          results: [
            {
              identifier: 'PMID:dup',
              normalized_identifier: 'PMID:dup',
              status: 'duplicate',
              message: 'This provider document has already been imported.',
              existing_document_id: 'doc-existing-1',
              filename: 'already-here.pdf',
            },
            resolvedRow('PMID:raced', 'raced-paper.pdf'),
          ],
        }],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        () => new Promise((resolve) => {
          resolveRacedListing = resolve;
        }),
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:dup\nPMID:raced' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));

      expect(await screen.findByText('You already have this paper in the Library')).toBeInTheDocument();
      const duplicateLink = screen.getByRole('link', { name: 'Open it in the Library to add its files.' });
      expect(duplicateLink).toHaveAttribute('href', '/weaviate/documents/doc-existing-1');

      // Only the resolved row gets "Choose supplements", never the duplicate row
      const chooseRacedButton = screen.getByRole('button', { name: 'Choose supplements for PMID:raced' });
      expect(screen.getAllByRole('button', { name: /^Choose supplements for / })).toHaveLength(1);

      // Expand to start the listing, then collapse BEFORE the listing settles
      await user.click(chooseRacedButton);
      expect(screen.getByText('Loading this paper\'s files...')).toBeInTheDocument();
      await user.click(chooseRacedButton);
      expect(screen.queryByText('Loading this paper\'s files...')).not.toBeInTheDocument();

      // Listing settles with paper_already_in_library while the row is collapsed
      await act(async () => {
        resolveRacedListing?.({
          ...fileListingFixture,
          existing_document_id: 'doc-existing-2',
          files: fileListingFixture.files.map((file) => ({
            ...file,
            tickable: false,
            not_tickable_reason: 'paper_already_in_library',
          })),
        });
      });

      // Parent row shows Card 8 + N5, Existing document (not Ready to import), and enabled Library button
      const allLibraryLinks = await screen.findAllByRole('link', { name: 'Open it in the Library to add its files.' });
      expect(allLibraryLinks.map((link) => link.getAttribute('href'))).toEqual([
        '/weaviate/documents/doc-existing-1',
        '/weaviate/documents/doc-existing-2',
      ]);
      expect(screen.queryByText('Ready to import')).not.toBeInTheDocument();
      expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /^Choose supplements for / })).not.toBeInTheDocument();

      const racedLibraryButton = screen.getByRole('button', { name: 'View raced-paper.pdf in Library' });
      expect(racedLibraryButton).toBeEnabled();
      await user.click(racedLibraryButton);
      expect(mockNavigate).toHaveBeenCalledWith('/weaviate/documents/doc-existing-2');
    });

    it('renders N6 and Card 38 Try again on listing failure while keeping main-paper import enabled', async () => {
      const user = userEvent.setup();
      let listingAttempts = 0;
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [resolvedRow('PMID:101', 'paper-101.pdf')],
          },
          defaultImportResponse,
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        () => {
          listingAttempts += 1;
          if (listingAttempts === 1) {
            return new Response(JSON.stringify({ detail: { error: 'file_listing_failed' } }), {
              status: 500,
              headers: { 'Content-Type': 'application/json' },
            });
          }
          if (listingAttempts === 2) {
            return new Response(
              JSON.stringify({ detail: { error: 'document_source_curator_token_unavailable' } }),
              {
                status: 409,
                headers: { 'Content-Type': 'application/json' },
              },
            );
          }
          return buildIdentifierListingFromFixture();
        },
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:101' } });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));

      expect(await screen.findByText(
        'Could not list this paper\'s files. You can import the main paper now and add supplements later from the Library.',
      )).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Resolve and Import' })).toBeEnabled();

      // Clicking Try again surfaces Card 9 sign-in refusal cleanly when the backend answers 409
      await user.click(screen.getByRole('button', { name: 'Try again' }));
      expect(await screen.findByText(
        'Sign in again to see this paper\'s files in ABC Literature.',
      )).toBeInTheDocument();
      expect(listingAttempts).toBe(2);

      // Clicking Try again once more refetches and succeeds
      await user.click(screen.getByRole('button', { name: 'Try again' }));
      expect(await screen.findByRole('checkbox', { name: 'Made_up_S20' })).toBeInTheDocument();
      expect(listingAttempts).toBe(3);

      // Main-only import still works with 0 supplements ticked
      await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));
      await screen.findByText('paper-from-api.pdf');
    });

    it('renders Card 41 texts for 422 file_not_tickable and paper_file_limit with Alliance and non-ABC provider labels', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [resolvedRow('GA:101', 'ga-paper.pdf')],
          },
          new Response(JSON.stringify({ detail: { code: 'file_not_tickable' } }), {
            status: 422,
            headers: { 'Content-Type': 'application/json' },
          }),
          new Response(JSON.stringify({ detail: { code: 'paper_file_limit', limit_value: 20 } }), {
            status: 422,
            headers: { 'Content-Type': 'application/json' },
          }),
          new Response(JSON.stringify({ detail: { code: 'paper_file_limit' } }), {
            status: 422,
            headers: { 'Content-Type': 'application/json' },
          }),
          {
            imported_count: 0,
            results: [
              {
                identifier: 'GA:101',
                normalized_identifier: 'GA:101',
                status: 'error',
                error_code: 'file_not_tickable',
                message: 'Backend fallback text.',
              },
            ],
          },
        ],
        nonAbcProviderConfig,
        emptyPdfJobsResponse,
        () => buildIdentifierListingFromFixture(),
      );
      render(<AddLiteraturePage />);

      await screen.findByText('Use Genome Archive identifiers.');
      fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'GA:101' } });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for GA:101' }));

      // Non-ABC provider label appears in N3 (never hardcoded ABC Literature)
      expect(await screen.findByText(
        'Not converted by Genome Archive yet. If you choose it, the import asks Genome Archive to convert it; the main paper does not wait for it.',
      )).toBeInTheDocument();
      expect(screen.queryByText(/ABC Literature/)).not.toBeInTheDocument();

      await user.click(screen.getByRole('checkbox', { name: 'Made_up_S40' }));
      const importButton = screen.getByRole('button', { name: 'Import with 1 supplement' });

      // 422 file_not_tickable uses configured short_label ('GA') and preserves the table/selection
      await user.click(importButton);
      expect(await screen.findByText(
        'This file can no longer be chosen: GA has not converted it and this import will not ask GA to.',
      )).toBeInTheDocument();
      expect(screen.getByRole('checkbox', { name: 'Made_up_S40' })).toBeChecked();

      // 422 paper_file_limit with limit_value: 20
      await user.click(screen.getByRole('button', { name: 'Import with 1 supplement' }));
      expect(await screen.findByText(
        'Too many files for one paper: at most 20, including the main paper.',
      )).toBeInTheDocument();

      // 422 paper_file_limit without limit_value falls back cleanly to N29
      await user.click(screen.getByRole('button', { name: 'Import with 1 supplement' }));
      expect(await screen.findByText('This screen cannot describe this file yet.')).toBeInTheDocument();

      // Per-row 200 OK file_not_tickable also renders Card 41 with configured short_label ('GA')
      await user.click(screen.getByRole('button', { name: 'Import with 1 supplement' }));
      expect(await screen.findByText(
        'This file can no longer be chosen: GA has not converted it and this import will not ask GA to.',
      )).toBeInTheDocument();
    });

    it('renders curator-plain omitted-sheet notes with a single checkbox per partly-rescued workbook', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [resolvedRow('PMID:101', 'paper-101.pdf')],
          },
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        () => {
          const listing = buildIdentifierListingFromFixture();
          return {
            ...listing,
            files: listing.files.map((file) => (
              file.provider_file_id === '20'
                ? {
                    ...file,
                    check: {
                      ...file.check,
                      sheet_summary: {
                        total_sheets: 5,
                        kept_sheets: 4,
                        omitted_sheets: [
                          {
                            index: 3,
                            name: 'Raw_Counts',
                            reason: 'table_row_too_wide',
                            measured_value: 9200,
                            limit_value: 7691,
                          },
                        ],
                      },
                    },
                  }
                : file
            )),
          };
        },
      );

      render(<AddLiteraturePage />);
      await screen.findByText('Use configured literature identifiers.');
      fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:101' } });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));

      const panel = await screen.findByLabelText('Supplements for PMID:101');
      expect(within(panel).getByText('1 of 5 sheets skipped (row too wide)')).toBeInTheDocument();
      expect(within(panel).getByText('Sheet 3 of 5 (Raw_Counts) not included: row too wide')).toBeInTheDocument();
      // Exactly one checkbox for the workbook (no nested per-sheet checkboxes).
      expect(within(panel).getAllByRole('checkbox', { name: 'Made_up_S20' })).toHaveLength(1);
    });

    it('renders Card 41 422 file_not_tickable with Alliance short_label ABC', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [resolvedRow('PMID:101', 'paper-101.pdf')],
          },
          new Response(JSON.stringify({ detail: { code: 'file_not_tickable' } }), {
            status: 422,
            headers: { 'Content-Type': 'application/json' },
          }),
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        () => buildIdentifierListingFromFixture(),
      );
      render(<AddLiteraturePage />);

      await screen.findByText('Use configured literature identifiers.');
      fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:101' } });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));
      await user.click(await screen.findByRole('checkbox', { name: 'Made_up_S40' }));
      await user.click(screen.getByRole('button', { name: 'Import with 1 supplement' }));

      expect(await screen.findByText(
        'This file can no longer be chosen: ABC has not converted it and this import will not ask ABC to.',
      )).toBeInTheDocument();
    });

    it('clears stale supplement selections when identifiers are edited', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [resolvedRow('PMID:101', 'paper-101.pdf')],
          },
          defaultImportResponse,
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        () => buildIdentifierListingFromFixture(),
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:101' } });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));
      await user.click(await screen.findByRole('checkbox', { name: 'Made_up_S20' }));
      expect(screen.getByRole('button', { name: 'Import with 1 supplement' })).toBeInTheDocument();

      // Edit identifiers box: stale selection clears and button reverts
      fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:999' } });
      const importButton = screen.getByRole('button', { name: 'Resolve and Import' });
      expect(importButton).toBeInTheDocument();

      await user.click(importButton);
      await screen.findByText('paper-from-api.pdf');
      expect(fetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/import/source-identifiers',
        expect.objectContaining({
          body: JSON.stringify({ identifiers: 'PMID:999' }),
        }),
      );
    });

    it('preserves the refused row choices on a 2-paper HTTP 200 batch with per-row file_not_tickable', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [
              resolvedRow('PMID:101', 'paper-101.pdf'),
              resolvedRow('PMID:202', 'paper-202.pdf'),
            ],
          },
          {
            imported_count: 1,
            results: [
              {
                identifier: 'PMID:101',
                normalized_identifier: 'PMID:101',
                status: 'imported',
                message: 'Import queued for background processing.',
                document_id: 'doc-101',
                job_id: 'job-101',
                filename: 'paper-101.pdf',
              },
              {
                identifier: 'PMID:202',
                normalized_identifier: 'PMID:202',
                status: 'error',
                error_code: 'file_not_tickable',
                message: 'Backend text.',
                filename: 'paper-202.pdf',
              },
            ],
          },
          new Response(JSON.stringify({ detail: 'Authentication provider unavailable' }), {
            status: 503,
            headers: { 'Content-Type': 'application/json' },
          }),
          {
            imported_count: 1,
            results: [
              {
                identifier: 'PMID:202',
                normalized_identifier: 'PMID:202',
                status: 'imported',
                message: 'Import queued for background processing.',
                document_id: 'doc-202',
                job_id: 'job-202',
                filename: 'paper-202.pdf',
              },
            ],
          },
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        () => buildIdentifierListingFromFixture(),
      );
      render(<AddLiteraturePage />);

      await screen.findByText('Use configured literature identifiers.');
      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:101\nPMID:202' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));

      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));
      const list101 = await screen.findByRole('list', { name: 'Files for PMID:101' });
      await user.click(within(list101).getByRole('checkbox', { name: 'Made_up_S20' }));

      await user.click(screen.getByRole('button', { name: 'Choose supplements for PMID:202' }));
      const list202 = await screen.findByRole('list', { name: 'Files for PMID:202' });
      await user.click(within(list202).getByRole('checkbox', { name: 'Made_up_S20' }));
      await user.click(within(list202).getByRole('checkbox', { name: 'Made_up_S40' }));

      await user.click(screen.getByRole('button', { name: 'Import with 3 supplements' }));

      // PMID:101 imported and cleared; PMID:202 refused with Card 41 and keeps its 2 ticked choices editable
      expect(await screen.findByText(
        'This file can no longer be chosen: ABC has not converted it and this import will not ask ABC to.',
      )).toBeInTheDocument();
      expect(screen.queryByRole('list', { name: 'Files for PMID:101' })).not.toBeInTheDocument();
      const preservedList202 = screen.getByRole('list', { name: 'Files for PMID:202' });
      expect(within(preservedList202).getByRole('checkbox', { name: 'Made_up_S20' })).toBeChecked();
      expect(within(preservedList202).getByRole('checkbox', { name: 'Made_up_S40' })).toBeChecked();
      expect(screen.getByRole('button', { name: 'Import with 2 supplements' })).toBeInTheDocument();

      // Untick the unconverted file on PMID:202; a non-coded 503 during recovery preserves Job job-101 and recovery scope
      await user.click(within(preservedList202).getByRole('checkbox', { name: 'Made_up_S40' }));
      await user.click(screen.getByRole('button', { name: 'Import with 1 supplement' }));
      expect(await screen.findByText('Authentication provider unavailable')).toBeInTheDocument();
      expect(screen.getByText('Job job-101')).toBeInTheDocument();
      expect(within(screen.getByRole('list', { name: 'Files for PMID:202' })).getByRole('checkbox', { name: 'Made_up_S20' })).toBeChecked();

      // Retry again: still posts ONLY PMID:202 and merges job-202 while keeping PMID:101's original imported row
      await user.click(screen.getByRole('button', { name: 'Import with 1 supplement' }));
      await screen.findByText('Job job-202');

      expect(screen.getByText('Job job-101')).toBeInTheDocument();
      expect(screen.getByText('paper-101.pdf')).toBeInTheDocument();
      expect(screen.getAllByText('Imported')).toHaveLength(2);
      expect(screen.queryByText('Duplicate')).not.toBeInTheDocument();

      const importCalls = vi.mocked(fetch).mock.calls.filter(
        ([input]) => String(input) === '/api/weaviate/documents/import/source-identifiers',
      );
      expect(importCalls).toHaveLength(3);
      for (const recoveryCall of importCalls.slice(1)) {
        const recoveryBody = JSON.parse((recoveryCall?.[1] as { body: string }).body) as {
          identifiers: string;
          supplements: Array<Record<string, unknown>>;
        };
        expect(recoveryBody).toEqual({
          identifiers: 'PMID:202',
          supplements: [
            {
              identifier: 'PMID:202',
              provider_file_id: '20',
              md5: 'original-md5-20',
              converted_md5: 'converted-md5-20',
            },
          ],
        });
      }
    });

    it('consumes each incoming row once when recovering duplicated file_not_tickable identifiers', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [
              resolvedRow('PMID:202', 'paper-202.pdf'),
              resolvedRow('PMID:202', 'paper-202.pdf'),
            ],
          },
          {
            imported_count: 0,
            results: [
              {
                identifier: 'PMID:202',
                normalized_identifier: 'PMID:202',
                status: 'error',
                error_code: 'file_not_tickable',
                message: 'Backend text.',
                filename: 'paper-202.pdf',
              },
              {
                identifier: 'PMID:202',
                normalized_identifier: 'PMID:202',
                status: 'error',
                error_code: 'file_not_tickable',
                message: 'Backend text.',
                filename: 'paper-202.pdf',
              },
            ],
          },
          {
            imported_count: 1,
            results: [
              {
                identifier: 'PMID:202',
                normalized_identifier: 'PMID:202',
                status: 'imported',
                message: 'Import queued for background processing.',
                document_id: 'doc-202',
                job_id: 'job-202',
                filename: 'paper-202.pdf',
              },
            ],
          },
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        () => buildIdentifierListingFromFixture(),
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:202\nPMID:202' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      const chooseButtons = await screen.findAllByRole('button', { name: 'Choose supplements for PMID:202' });
      await user.click(chooseButtons[0]!);
      const lists = await screen.findAllByRole('list', { name: 'Files for PMID:202' });
      await user.click(within(lists[0]!).getByRole('checkbox', { name: 'Made_up_S40' }));

      await user.click(screen.getByRole('button', { name: 'Import with 1 supplement' }));
      await screen.findAllByText(
        'This file can no longer be chosen: ABC has not converted it and this import will not ask ABC to.',
      );

      // Untick and recover: job-202 renders exactly once (duplicate deduplicated row is dropped)
      const preservedLists = screen.getAllByRole('list', { name: 'Files for PMID:202' });
      await user.click(within(preservedLists[0]!).getByRole('checkbox', { name: 'Made_up_S40' }));
      await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));

      expect(await screen.findAllByText('Job job-202')).toHaveLength(1);
    });

    it('lets an in-flight file listing complete cleanly after a 422 import refusal without wedging in loading', async () => {
      const user = userEvent.setup();
      let resolveListing202: ((payload: unknown) => void) | undefined;
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [
              resolvedRow('PMID:101', 'paper-101.pdf'),
              resolvedRow('PMID:202', 'paper-202.pdf'),
            ],
          },
          new Response(JSON.stringify({ detail: { code: 'paper_file_limit', limit_value: 20 } }), {
            status: 422,
            headers: { 'Content-Type': 'application/json' },
          }),
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        (identifier) => {
          if (identifier === 'PMID:202') {
            return new Promise((resolve) => {
              resolveListing202 = resolve;
            });
          }
          return buildIdentifierListingFromFixture();
        },
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:101\nPMID:202' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));

      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));
      const list101 = await screen.findByRole('list', { name: 'Files for PMID:101' });
      await user.click(within(list101).getByRole('checkbox', { name: 'Made_up_S20' }));

      // Start listing PMID:202 (remains in-flight) then trigger an import that fails with 422
      await user.click(screen.getByRole('button', { name: 'Choose supplements for PMID:202' }));
      expect(screen.getByText('Loading this paper\'s files...')).toBeInTheDocument();

      await user.click(screen.getByRole('button', { name: 'Import with 1 supplement' }));
      expect(await screen.findByText(
        'Too many files for one paper: at most 20, including the main paper.',
      )).toBeInTheDocument();

      // Now PMID:202's listing completes and transitions out of loading cleanly
      await act(async () => {
        resolveListing202?.(buildIdentifierListingFromFixture());
      });
      expect(await screen.findByRole('list', { name: 'Files for PMID:202' })).toBeInTheDocument();
      expect(screen.queryByText('Loading this paper\'s files...')).not.toBeInTheDocument();
    });

    it('handles document_source_import_disabled 503 on both listing (no N6) and POST (preserves results and selections)', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [
              resolvedRow('PMID:101', 'paper-101.pdf'),
              resolvedRow('PMID:202', 'paper-202.pdf'),
            ],
          },
          new Response(JSON.stringify({ detail: 'Document-source import is disabled' }), {
            status: 503,
            headers: { 'Content-Type': 'application/json' },
          }),
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        (identifier) => {
          if (identifier === 'PMID:202') {
            return new Response(
              JSON.stringify({ detail: { error: 'document_source_import_disabled' } }),
              {
                status: 503,
                headers: { 'Content-Type': 'application/json' },
              },
            );
          }
          return buildIdentifierListingFromFixture();
        },
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:101\nPMID:202' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));

      // Listing 503 document_source_import_disabled suppresses the panel, Choose supplements (NEVER N6), and Ready to import
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:202' }));
      await act(async () => undefined);
      expect(screen.queryByText(
        'Could not list this paper\'s files. You can import the main paper now and add supplements later from the Library.',
      )).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Choose supplements for PMID:202' })).not.toBeInTheDocument();
      const row202 = screen.getByText('paper-202.pdf').closest('tr');
      expect(row202).not.toBeNull();
      expect(within(row202!).queryByText('Ready to import')).not.toBeInTheDocument();

      // Tick a supplement on PMID:101, then hit plain-string 503 disabled on POST
      await user.click(screen.getByRole('button', { name: 'Choose supplements for PMID:101' }));
      const list101 = await screen.findByRole('list', { name: 'Files for PMID:101' });
      await user.click(within(list101).getByRole('checkbox', { name: 'Made_up_S20' }));
      await user.click(screen.getByRole('button', { name: 'Import with 1 supplement' }));

      expect(await screen.findByText('Document-source import is disabled')).toBeInTheDocument();
      // Resolved results and ticked supplement remain intact
      expect(screen.getByText('paper-101.pdf')).toBeInTheDocument();
      expect(within(screen.getByRole('list', { name: 'Files for PMID:101' })).getByRole('checkbox', { name: 'Made_up_S20' })).toBeChecked();
    });

    it('renders paper_not_importable for empty non-ready listings and omits "no other files" when hidden files exist', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [{
          imported_count: 0,
          results: [
            resolvedRow('PMID:missing', 'missing-source.pdf'),
            resolvedRow('PMID:hidden', 'hidden-only.pdf'),
            resolvedRow('PMID:mainonly', 'main-only.pdf'),
          ],
        }],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        (identifier) => {
          if (identifier === 'PMID:missing') {
            return {
              ...fileListingFixture,
              main_status: 'no_source_artifact',
              not_shown_count: 0,
              duplicate_copies_count: 0,
              files: [],
            };
          }
          if (identifier === 'PMID:hidden') {
            return {
              ...fileListingFixture,
              main_status: 'ready',
              not_shown_count: 2,
              duplicate_copies_count: 0,
              files: [
                {
                  ...fileListingFixture.files[0],
                  in_this_paper: false,
                  tickable: true,
                  not_tickable_reason: null,
                },
              ],
            };
          }
          return {
            ...fileListingFixture,
            main_status: 'ready',
            not_shown_count: 0,
            duplicate_copies_count: 0,
            files: [
              {
                ...fileListingFixture.files[0],
                in_this_paper: false,
                tickable: true,
                not_tickable_reason: null,
              },
            ],
          };
        },
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:missing\nPMID:hidden\nPMID:mainonly' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));

      // Empty listing with main_status: no_source_artifact shows paper_not_importable
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:missing' }));
      expect(await screen.findByText('This paper cannot be imported from ABC Literature')).toBeInTheDocument();
      expect(screen.queryByText('ABC Literature has no other files for this paper.')).not.toBeInTheDocument();

      // Main-only listing with not_shown_count: 2 shows hidden count, NOT "has no other files"
      await user.click(screen.getByRole('button', { name: 'Choose supplements for PMID:hidden' }));
      expect(await screen.findByText(
        '2 more files in ABC Literature are not listed because you cannot open them.',
      )).toBeInTheDocument();
      expect(screen.queryByText('ABC Literature has no other files for this paper.')).not.toBeInTheDocument();

      // Main-only listing with zero hidden and zero duplicate copies shows "has no other files"
      await user.click(screen.getByRole('button', { name: 'Choose supplements for PMID:mainonly' }));
      expect(await screen.findByText('ABC Literature has no other files for this paper.')).toBeInTheDocument();
    });

    it('sends raw non-canonical identifiers across multi-paper supplement selections', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [
              resolvedRow('23970418', 'paper-raw.pdf', 'PMID:23970418'),
              resolvedRow('PMID:202', 'paper-202.pdf', 'PMID:202'),
            ],
          },
          defaultImportResponse,
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        () => buildIdentifierListingFromFixture(),
      );
      render(<AddLiteraturePage />);

      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: '23970418\nPMID:202' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));

      await user.click(await screen.findByRole('button', { name: 'Choose supplements for 23970418' }));
      const rawList = await screen.findByRole('list', { name: 'Files for 23970418' });
      await user.click(within(rawList).getByRole('checkbox', { name: 'Made_up_S20' }));

      await user.click(screen.getByRole('button', { name: 'Choose supplements for PMID:202' }));
      const secondList = await screen.findByRole('list', { name: 'Files for PMID:202' });
      await user.click(within(secondList).getByRole('checkbox', { name: 'Made_up_S40' }));

      await user.click(screen.getByRole('button', { name: 'Import with 2 supplements' }));
      await screen.findByText('paper-from-api.pdf');

      const importCall = vi.mocked(fetch).mock.calls.find(
        ([input]) => String(input) === '/api/weaviate/documents/import/source-identifiers',
      );
      const body = JSON.parse((importCall?.[1] as { body: string }).body) as {
        identifiers: string;
        supplements: Array<Record<string, unknown>>;
      };
      expect(body).toEqual({
        identifiers: '23970418\nPMID:202',
        supplements: [
          {
            identifier: '23970418',
            provider_file_id: '20',
            md5: 'original-md5-20',
            converted_md5: 'converted-md5-20',
          },
          {
            identifier: 'PMID:202',
            provider_file_id: '40',
            md5: 'original-md5-40',
            converted_md5: null,
          },
        ],
      });
    });

    it('aborts and ignores stale in-flight listings on identifier edit, re-resolve, and tab switch', async () => {
      const user = userEvent.setup();
      const capturedSignals: AbortSignal[] = [];
      const resolvers: Array<(payload: unknown) => void> = [];
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [resolvedRow('PMID:101', 'paper-101.pdf')],
          },
          {
            imported_count: 0,
            results: [resolvedRow('PMID:101', 'paper-101.pdf')],
          },
          {
            imported_count: 0,
            results: [resolvedRow('PMID:101', 'paper-101.pdf')],
          },
        ],
        allianceProviderConfig,
        emptyPdfJobsResponse,
        (_identifier, init) => {
          if (init?.signal) {
            capturedSignals.push(init.signal);
          }
          return new Promise((resolve) => {
            resolvers.push(resolve);
          });
        },
      );
      render(<AddLiteraturePage />);

      // 1) Re-resolve aborts and ignores prior in-flight listing
      fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:101' } });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));
      expect(capturedSignals[0]?.aborted).toBe(false);

      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      expect(capturedSignals[0]?.aborted).toBe(true);
      await act(async () => {
        resolvers[0]?.(buildIdentifierListingFromFixture());
      });
      expect(screen.queryByRole('list', { name: 'Files for PMID:101' })).not.toBeInTheDocument();

      // 2) Identifier edit aborts and ignores in-flight listing
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));
      expect(capturedSignals[1]?.aborted).toBe(false);

      fireEvent.change(screen.getByLabelText('Source identifiers'), { target: { value: 'PMID:101 ' } });
      expect(capturedSignals[1]?.aborted).toBe(true);
      await act(async () => {
        resolvers[1]?.(buildIdentifierListingFromFixture());
      });
      expect(screen.queryByRole('list', { name: 'Files for PMID:101' })).not.toBeInTheDocument();

      // 3) Mode/tab switch aborts and ignores in-flight listing
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));
      expect(capturedSignals[2]?.aborted).toBe(false);

      await user.click(screen.getByRole('tab', { name: /Upload PDFs/i }));
      expect(capturedSignals[2]?.aborted).toBe(true);
      await act(async () => {
        resolvers[2]?.(buildIdentifierListingFromFixture());
      });
      expect(screen.queryByRole('list', { name: 'Files for PMID:101' })).not.toBeInTheDocument();
    });

    it('shows paused status while hidden, auto-resumes on visible tab return, supports instant Cancel, and navigates to Library Files for Retry / Add', async () => {
      const user = userEvent.setup();
      const pausedJob = {
        job_id: 'job-paused-lit-1',
        document_id: 'doc-paused-lit-1',
        user_id: 7,
        filename: 'long-wait-paper.pdf',
        status: 'paused',
        current_stage: WAITING_FOR_SUPPLEMENTS_STAGE,
        progress_percentage: 40,
        message: 'Sign in to resume waiting for supplements.',
        cancel_requested: false,
        error_message: null,
        metadata: {
          ...supplementWaitMetadataFixture.mixed_waiting,
          pause_reason: 'auth_expired',
        },
        created_at: '2026-12-07T09:00:00Z',
        updated_at: '2026-12-07T10:00:00Z',
        completed_at: null,
      };
      const resumedJob = {
        ...pausedJob,
        status: 'pending',
        message: 'Resuming supplement wait',
        metadata: {
          ...supplementWaitMetadataFixture.mixed_waiting,
        },
        updated_at: '2026-12-07T10:05:00Z',
      };
      const cancelledJob = {
        ...pausedJob,
        status: 'cancelled',
        current_stage: 'cancelled',
        cancel_requested: true,
        message: 'Processing cancelled by user request',
        updated_at: '2026-12-07T10:06:00Z',
        completed_at: '2026-12-07T10:06:00Z',
      };
      const completedLeftOutJob = {
        ...pausedJob,
        job_id: 'job-left-out-lit-2',
        document_id: 'doc-left-out-2',
        filename: 'needs-retry-paper.pdf',
        status: 'completed',
        current_stage: 'completed',
        progress_percentage: 100,
        message: 'Supplements finished',
        metadata: {
          job_kind: 'supplement_wait',
          supplements: [
            {
              provider_file_id: 'supp-failed-1',
              display_name: 'Failed_S1.pdf',
              state: 'left_out',
              reason_code: 'provider_conversion_failed',
            },
          ],
        },
        completed_at: '2026-12-07T10:10:00Z',
      };

      let currentJobs: unknown[] = [pausedJob, completedLeftOutJob];
      let resumeCalls = 0;
      let cancelCalls = 0;
      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith('/api/weaviate/documents/source-provider')) {
          return okJson({
            provider: 'abc_literature',
            import_enabled: true,
            presentation: {
              display_label: 'ABC Literature',
              short_label: 'ABC',
              identifier_help_label: 'Use ABC identifiers.',
              identifier_examples: ['PMID:123'],
            },
          });
        }
        if (url.endsWith('/api/weaviate/pdf-jobs/job-paused-lit-1/resume') && init?.method === 'POST') {
          resumeCalls += 1;
          currentJobs = [resumedJob, completedLeftOutJob];
          return okJson(resumedJob);
        }
        if (url.endsWith('/api/weaviate/pdf-jobs/job-paused-lit-1/cancel') && init?.method === 'POST') {
          cancelCalls += 1;
          currentJobs = [cancelledJob, completedLeftOutJob];
          return okJson({
            success: true,
            message: 'Import cancelled. It had already stopped running, so it was ended now.',
            job: cancelledJob,
          });
        }
        if (url.includes('/api/weaviate/pdf-jobs')) {
          return okJson({ jobs: currentJobs, total: currentJobs.length, limit: 50, offset: 0 });
        }
        return okJson(defaultImportResponse);
      }));

      // Start hidden so paused UI renders without immediately firing auto-resume.
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      render(<AddLiteraturePage />);

      expect(await screen.findByText('40% • Paused — open AI Curation to continue')).toBeInTheDocument();
      expect(screen.getByText('Paused')).toBeInTheDocument();
      expect(resumeCalls).toBe(0);

      // Instant Cancel is enabled on paused jobs, and Retry / Add in Library opens Files section.
      const retryButton = screen.getByRole('button', { name: 'Retry / Add in Library' });
      await user.click(retryButton);
      expect(mockNavigate).toHaveBeenCalledWith('/weaviate/documents/doc-left-out-2?section=files');

      // Return to visible tab -> automatic read-only resume fires once and updates card to Pending.
      await act(async () => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
        document.dispatchEvent(new Event('visibilitychange'));
      });
      expect(await screen.findByText('40% • Resuming supplement wait')).toBeInTheDocument();
      expect(resumeCalls).toBe(1);

      // Clicking Cancel immediately cancels and updates UI.
      const cancelButtons = screen.getAllByRole('button', { name: 'Cancel' });
      await user.click(cancelButtons[0]);
      expect(await screen.findByText('Cancelled')).toBeInTheDocument();
      expect(cancelCalls).toBe(1);
    });

    it('recovers automatically after a transient 503 while SSE is quiet and surfaces a permanent 409 recovery instruction beside Cancel', async () => {
      vi.stubEnv('VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS', '30');
      vi.stubEnv('VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS', '120');

      const transientJob = {
        job_id: 'job-transient-503',
        document_id: 'doc-transient-503',
        user_id: 7,
        filename: 'recover-paper.pdf',
        status: 'paused',
        current_stage: WAITING_FOR_SUPPLEMENTS_STAGE,
        progress_percentage: 20,
        message: 'Supplement wait interrupted. Resume to check conversion status.',
        cancel_requested: false,
        error_message: null,
        metadata: {
          ...supplementWaitMetadataFixture.mixed_waiting,
          pause_reason: 'backend_restart',
        },
        created_at: '2026-12-07T09:00:00Z',
        updated_at: '2026-12-07T10:00:00Z',
        completed_at: null,
      };
      const resumedTransientJob = {
        ...transientJob,
        status: 'pending',
        message: 'Resuming supplement wait',
        metadata: { ...supplementWaitMetadataFixture.mixed_waiting },
        updated_at: '2026-12-07T10:01:00Z',
      };
      const permanent409Job = {
        ...transientJob,
        job_id: 'job-preupgrade-409',
        document_id: 'doc-preupgrade-409',
        filename: 'legacy-wait.pdf',
      };

      let transientAttempts = 0;
      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith('/api/weaviate/documents/source-provider')) {
          return okJson(defaultProviderConfiguration);
        }
        if (url.endsWith('/api/weaviate/pdf-jobs/job-transient-503/resume') && init?.method === 'POST') {
          transientAttempts += 1;
          if (transientAttempts === 1) {
            return new Response(JSON.stringify({ detail: 'Upstream busy' }), { status: 503 });
          }
          return okJson(resumedTransientJob);
        }
        if (url.endsWith('/api/weaviate/pdf-jobs/job-preupgrade-409/resume') && init?.method === 'POST') {
          return new Response(
            JSON.stringify({
              detail: 'The original selection is unavailable. Cancel this wait and select the files again.',
            }),
            { status: 409 },
          );
        }
        if (url.includes('/api/weaviate/pdf-jobs')) {
          return okJson({
            jobs: [transientAttempts >= 2 ? resumedTransientJob : transientJob, permanent409Job],
            total: 2,
            limit: 50,
            offset: 0,
          });
        }
        return okJson(defaultImportResponse);
      }));

      render(<AddLiteraturePage />);

      // Transient 503 recovers automatically after cooldown even though SSE emitted nothing.
      expect(await screen.findByText('20% • Resuming supplement wait')).toBeInTheDocument();
      expect(transientAttempts).toBe(2);

      // Permanent 409 displays the backend's recovery instruction beside Cancel.
      expect(
        await screen.findByText(
          '20% • The original selection is unavailable. Cancel this wait and select the files again.',
        ),
      ).toBeInTheDocument();
      vi.unstubAllEnvs();
    });

    it('discovers older paused jobs on visible return after a hidden initial load and ignores late history responses after unmount', async () => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      const olderPausedJob = {
        job_id: 'job-older-paused-page2',
        document_id: 'doc-older-paused',
        filename: 'older-paused.pdf',
        status: 'paused',
        current_stage: 'waiting_for_supplements',
        progress_percentage: 20,
        message: 'Sign in to resume waiting for supplements.',
        cancel_requested: false,
        error_message: null,
        metadata: {
          ...supplementWaitMetadataFixture.mixed_waiting,
          pause_reason: 'auth_expired',
        },
        created_at: '2026-12-07T08:00:00Z',
        updated_at: '2026-12-07T09:00:00Z',
        completed_at: null,
      };
      const resumedOlderJob = {
        ...olderPausedJob,
        status: 'pending',
        message: 'Resuming supplement wait',
        updated_at: '2026-12-07T10:05:00Z',
      };

      let filteredDiscoveryCalls = 0;
      let resumeOlderCalls = 0;
      let releaseSecondHistory: ((res: Response) => void) | null = null;
      let historyCalls = 0;

      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith('/api/weaviate/documents/source-provider')) {
          return okJson(defaultProviderConfiguration);
        }
        if (url.includes('/api/weaviate/pdf-jobs') && url.includes('status=paused')) {
          filteredDiscoveryCalls += 1;
          return okJson({ jobs: [olderPausedJob], total: 1, limit: 50, offset: 0 });
        }
        if (url.endsWith('/api/weaviate/pdf-jobs/job-older-paused-page2/resume') && init?.method === 'POST') {
          resumeOlderCalls += 1;
          return okJson(resumedOlderJob);
        }
        if (url.includes('/api/weaviate/pdf-jobs')) {
          historyCalls += 1;
          if (historyCalls === 2) {
            return await new Promise<Response>((resolve) => {
              releaseSecondHistory = resolve;
            });
          }
          return okJson({
            jobs: [
              {
                ...olderPausedJob,
                job_id: 'job-completed-newest',
                document_id: 'doc-newest',
                filename: 'newest.pdf',
                status: 'completed',
                current_stage: 'completed',
                progress_percentage: 100,
              },
            ],
            total: 100,
            limit: 50,
            offset: 0,
          });
        }
        return okJson(defaultImportResponse);
      }));

      const view = render(<AddLiteraturePage />);
      await waitFor(() => {
        expect(historyCalls).toBe(1);
      });
      // Initial hidden load must NOT call filtered discovery or resume.
      expect(filteredDiscoveryCalls).toBe(0);
      expect(resumeOlderCalls).toBe(0);

      // Returning visible triggers filtered discovery and resumes the older paused job on page 2.
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
      document.dispatchEvent(new Event('visibilitychange'));
      await waitFor(() => {
        expect(filteredDiscoveryCalls).toBe(1);
        expect(resumeOlderCalls).toBe(1);
      });
      view.unmount();

      // Mount a second instance whose initial history fetch resolves AFTER unmount:
      // the late response must NOT kick off filtered discovery or call resume without a signal.
      const secondView = render(<AddLiteraturePage />);
      await waitFor(() => {
        expect(historyCalls).toBe(2);
        expect(releaseSecondHistory).not.toBeNull();
      });
      secondView.unmount();
      releaseSecondHistory!(okJson({
        jobs: [{ ...olderPausedJob, job_id: 'job-completed-after-unmount', status: 'completed' }],
        total: 100,
        limit: 50,
        offset: 0,
      }));
      await Promise.resolve();
      await Promise.resolve();
      expect(filteredDiscoveryCalls).toBe(1);
      expect(resumeOlderCalls).toBe(1);
    });

    it('renders provider file sizes on Add Literature file rows when present and renders nothing when absent', async () => {
      const user = userEvent.setup();
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [
              {
                identifier: 'PMID:101',
                normalized_identifier: 'PMID:101',
                status: 'resolved',
                message: 'Resolved',
                filename: 'paper-101.pdf',
              },
            ],
          },
        ],
        defaultProviderConfiguration,
        emptyPdfJobsResponse,
        () => ({
          ...fileListingFixture,
          files: [
            {
              ...fileListingFixture.files[0],
              in_this_paper: false,
              paper_file_id: null,
              tickable: true,
              not_tickable_reason: null,
              size_bytes: 2_400_000,
            },
            {
              ...fileListingFixture.files[1],
              size_bytes: 12_000,
            },
            {
              ...fileListingFixture.files[2],
              size_bytes: 850,
            },
            {
              ...fileListingFixture.files[3],
              tickable: true,
              not_tickable_reason: null,
              size_bytes: 0,
            },
            {
              ...fileListingFixture.files[4],
              size_bytes: null,
            },
          ],
        }),
      );

      render(<AddLiteraturePage />);
      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:101' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await user.click(await screen.findByRole('button', { name: 'Choose supplements for PMID:101' }));

      const fileList = await screen.findByRole('list', { name: 'Files for PMID:101' });
      const rows = within(fileList).getAllByRole('listitem');
      expect(rows).toHaveLength(5);

      // Present sizes render human-readable values while preserving clean checkbox accessible names.
      expect(within(rows[0]!).getByRole('checkbox', { name: 'Made_up_main' })).toBeChecked();
      expect(within(rows[0]!).getByText('2.4 MB')).toBeInTheDocument();

      expect(within(rows[1]!).getByRole('checkbox', { name: 'Made_up_S20' })).not.toBeChecked();
      expect(within(rows[1]!).getByText('12 KB')).toBeInTheDocument();

      expect(within(rows[2]!).getByText('850 B')).toBeInTheDocument();

      expect(within(rows[3]!).getByRole('checkbox', { name: 'Made_up_S40' })).not.toBeChecked();
      expect(within(rows[3]!).getByText('0 B')).toBeInTheDocument();

      // Absent size renders nothing (no placeholder text or stray punctuation/separators).
      expect(rows[4]!.textContent).toBe('Made_up_S50Large data file. Files like this are not read.');
    });

    it('shows non-blocking scope warnings on resolved rows and summary banner while allowing import', async () => {
      const user = userEvent.setup();
      const warningMessage = (
        'This reference is marked outside the GROUP_A scope (currently in: GROUP_B). '
        + 'Saving annotations upstream will move it into the GROUP_A scope.'
      );
      stubRoutedFetch([
        {
          imported_count: 0,
          results: [
            {
              identifier: 'PMID:23970418',
              normalized_identifier: 'PMID:23970418',
              status: 'resolved',
              message: 'Ready to import.',
              filename: 'FBrf0223182.pdf',
              scope_warning: {
                code: 'outside_corpus',
                label: 'Outside GROUP_A scope',
                message: warningMessage,
                member_groups: ['GROUP_B'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '4040596',
                converted_artifact_id: '4672234',
                source_md5: SOURCE_MD5,
              },
            },
          ],
        },
        {
          imported_count: 1,
          results: [
            {
              identifier: 'PMID:23970418',
              normalized_identifier: 'PMID:23970418',
              status: 'imported',
              message: 'Import queued for background processing.',
              document_id: 'doc-api-1',
              job_id: 'job-api-1',
              filename: 'FBrf0223182.pdf',
              scope_warning: {
                code: 'outside_corpus',
                label: 'Outside GROUP_A scope',
                message: warningMessage,
                member_groups: ['GROUP_B'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '4040596',
                converted_artifact_id: '4672234',
                source_md5: SOURCE_MD5,
              },
            },
          ],
        },
      ]);

      render(<AddLiteraturePage />);
      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:23970418' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));

      // Row shows both the crisp warning chip and the warning alert message.
      expect(await screen.findByTestId('scope-warning-chip-0')).toHaveTextContent('Outside GROUP_A scope');
      const warningRow = screen.getByTestId('scope-warning-row-0');
      expect(within(warningRow).getByRole('alert')).toHaveTextContent(warningMessage);

      // Resolve summary banner notes the scope warning count neutrally.
      expect(screen.getByRole('status')).toHaveTextContent(
        'Resolved 1 of 1 identifier. 1 result has a scope warning — review warnings in Identifier Results; no imports were started.',
      );

      // Import stays completely non-blocking.
      const importButton = screen.getByRole('button', { name: 'Resolve and Import' });
      expect(importButton).toBeEnabled();
      await user.click(importButton);

      await waitFor(() => {
        expect(screen.getByRole('status')).toHaveTextContent(
          'Started 1 import job. 1 result has a scope warning — review warnings in Identifier Results; progress remains visible in PDF Jobs.',
        );
      });
      expect(screen.getByTestId('scope-warning-chip-0')).toHaveTextContent('Outside GROUP_A scope');
      expect(within(screen.getByTestId('scope-warning-row-0')).getByRole('alert')).toHaveTextContent(warningMessage);
    });

    it('keeps unconfirmed corpus membership warnings neutral in Resolve and Import summaries', async () => {
      const user = userEvent.setup();
      const unconfirmedMessage = (
        'This reference is not yet confirmed in the GROUP_A scope (currently in: GROUP_B, GROUP_C). '
        + 'Saving annotations upstream will add it to the GROUP_A scope.'
      );
      stubRoutedFetch([
        {
          imported_count: 0,
          results: [
            {
              identifier: 'AGRKB:101',
              normalized_identifier: 'AGRKB:101',
              status: 'resolved',
              message: 'Ready to import.',
              filename: 'unconfirmed.pdf',
              scope_warning: {
                code: 'unconfirmed_corpus',
                label: 'Not confirmed in GROUP_A scope',
                message: unconfirmedMessage,
                member_groups: ['GROUP_B', 'GROUP_C'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '501',
                converted_artifact_id: '502',
                source_md5: SOURCE_MD5,
              },
            },
          ],
        },
        {
          imported_count: 1,
          results: [
            {
              identifier: 'AGRKB:101',
              normalized_identifier: 'AGRKB:101',
              status: 'imported',
              message: 'Import queued for background processing.',
              document_id: 'doc-unconfirmed-1',
              job_id: 'job-unconfirmed-1',
              filename: 'unconfirmed.pdf',
              scope_warning: {
                code: 'unconfirmed_corpus',
                label: 'Not confirmed in GROUP_A scope',
                message: unconfirmedMessage,
                member_groups: ['GROUP_B', 'GROUP_C'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '501',
                converted_artifact_id: '502',
                source_md5: SOURCE_MD5,
              },
            },
          ],
        },
      ]);

      render(<AddLiteraturePage />);
      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'AGRKB:101' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve' }));

      expect(await screen.findByTestId('scope-warning-chip-0')).toHaveTextContent('Not confirmed in GROUP_A scope');
      expect(within(screen.getByTestId('scope-warning-row-0')).getByRole('alert')).toHaveTextContent(unconfirmedMessage);
      const resolveBanner = screen.getByRole('status');
      expect(resolveBanner).toHaveTextContent(
        'Resolved 1 of 1 identifier. 1 result has a scope warning — review warnings in Identifier Results; no imports were started.',
      );
      expect(resolveBanner).not.toHaveTextContent(/outside your scope/i);

      await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));

      await waitFor(() => {
        expect(screen.getByRole('status')).toHaveTextContent(
          'Started 1 import job. 1 result has a scope warning — review warnings in Identifier Results; progress remains visible in PDF Jobs.',
        );
      });
      expect(screen.getByRole('status')).not.toHaveTextContent(/outside your scope/i);
      expect(screen.getByTestId('scope-warning-chip-0')).toHaveTextContent('Not confirmed in GROUP_A scope');
      expect(within(screen.getByTestId('scope-warning-row-0')).getByRole('alert')).toHaveTextContent(unconfirmedMessage);
    });

    it('keeps duplicate-only and mixed duplicate/import summaries neutral for unconfirmed corpus warnings', async () => {
      const user = userEvent.setup();
      const unconfirmedMessage = (
        'This reference is not yet confirmed in the GROUP_A scope (currently in: GROUP_B). '
        + 'Saving annotations upstream will add it to the GROUP_A scope.'
      );
      const outsideMessage = (
        'This reference is marked outside the GROUP_A scope (currently in: GROUP_C). '
        + 'Saving annotations upstream will move it into the GROUP_A scope.'
      );
      stubRoutedFetch([
        {
          imported_count: 0,
          results: [
            {
              identifier: 'AGRKB:201',
              normalized_identifier: 'AGRKB:201',
              status: 'duplicate',
              message: 'This provider document has already been imported.',
              existing_document_id: 'doc-dup-unconfirmed',
              filename: 'dup-unconfirmed.pdf',
              scope_warning: {
                code: 'unconfirmed_corpus',
                label: 'Not confirmed in GROUP_A scope',
                message: unconfirmedMessage,
                member_groups: ['GROUP_B'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '201',
                source_md5: SOURCE_MD5,
              },
            },
            {
              identifier: 'AGRKB:202',
              normalized_identifier: 'AGRKB:202',
              status: 'duplicate',
              message: 'This provider document has already been imported.',
              existing_document_id: 'doc-dup-in-scope',
              filename: 'dup-in-scope.pdf',
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '202',
                source_md5: SOURCE_MD5,
              },
            },
          ],
        },
        {
          imported_count: 0,
          results: [
            {
              identifier: 'AGRKB:201',
              normalized_identifier: 'AGRKB:201',
              status: 'duplicate',
              message: 'This provider document has already been imported.',
              existing_document_id: 'doc-dup-unconfirmed',
              filename: 'dup-unconfirmed.pdf',
              scope_warning: {
                code: 'unconfirmed_corpus',
                label: 'Not confirmed in GROUP_A scope',
                message: unconfirmedMessage,
                member_groups: ['GROUP_B'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '201',
                source_md5: SOURCE_MD5,
              },
            },
            {
              identifier: 'AGRKB:202',
              normalized_identifier: 'AGRKB:202',
              status: 'duplicate',
              message: 'This provider document has already been imported.',
              existing_document_id: 'doc-dup-in-scope',
              filename: 'dup-in-scope.pdf',
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '202',
                source_md5: SOURCE_MD5,
              },
            },
          ],
        },
        {
          imported_count: 0,
          results: [
            {
              identifier: 'AGRKB:201',
              normalized_identifier: 'AGRKB:201',
              status: 'resolved',
              message: 'Ready to import.',
              filename: 'unconfirmed-ready.pdf',
              scope_warning: {
                code: 'unconfirmed_corpus',
                label: 'Not confirmed in GROUP_A scope',
                message: unconfirmedMessage,
                member_groups: ['GROUP_B'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '201',
                source_md5: SOURCE_MD5,
              },
            },
            {
              identifier: 'AGRKB:202',
              normalized_identifier: 'AGRKB:202',
              status: 'duplicate',
              message: 'This provider document has already been imported.',
              existing_document_id: 'doc-dup-outside',
              filename: 'dup-outside.pdf',
              scope_warning: {
                code: 'outside_corpus',
                label: 'Outside GROUP_A scope',
                message: outsideMessage,
                member_groups: ['GROUP_C'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '202',
                source_md5: SOURCE_MD5,
              },
            },
          ],
        },
        {
          imported_count: 1,
          results: [
            {
              identifier: 'AGRKB:201',
              normalized_identifier: 'AGRKB:201',
              status: 'imported',
              message: 'Import queued for background processing.',
              document_id: 'doc-imported-unconfirmed',
              job_id: 'job-imported-unconfirmed',
              filename: 'unconfirmed-ready.pdf',
              scope_warning: {
                code: 'unconfirmed_corpus',
                label: 'Not confirmed in GROUP_A scope',
                message: unconfirmedMessage,
                member_groups: ['GROUP_B'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '201',
                source_md5: SOURCE_MD5,
              },
            },
            {
              identifier: 'AGRKB:202',
              normalized_identifier: 'AGRKB:202',
              status: 'duplicate',
              message: 'This provider document has already been imported.',
              existing_document_id: 'doc-dup-outside',
              filename: 'dup-outside.pdf',
              scope_warning: {
                code: 'outside_corpus',
                label: 'Outside GROUP_A scope',
                message: outsideMessage,
                member_groups: ['GROUP_C'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '202',
                source_md5: SOURCE_MD5,
              },
            },
          ],
        },
      ]);

      render(<AddLiteraturePage />);
      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'AGRKB:201\nAGRKB:202' },
      });

      // Duplicate-only Resolve uses the neutral warning count without claiming outside scope.
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await waitFor(() => {
        expect(screen.getByRole('status')).toHaveTextContent(
          '2 identifiers are already in your library. 1 result has a scope warning — open them or review warnings in Identifier Results.',
        );
      });
      expect(screen.getByRole('status')).not.toHaveTextContent(/outside your scope/i);
      expect(screen.getByTestId('scope-warning-chip-0')).toHaveTextContent('Not confirmed in GROUP_A scope');
      expect(within(screen.getByTestId('scope-warning-row-0')).getByRole('alert')).toHaveTextContent(unconfirmedMessage);
      expect(screen.queryByTestId('scope-warning-chip-1')).not.toBeInTheDocument();

      // Duplicate-only Import uses the same neutral warning count.
      await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));
      await waitFor(() => {
        expect(screen.getByRole('status')).toHaveTextContent(
          '2 identifiers are already in your library. 1 result has a scope warning — open them or review warnings in Identifier Results.',
        );
      });
      expect(screen.getByRole('status')).not.toHaveTextContent(/outside your scope/i);

      // Mixed Resolve (resolved unconfirmed + duplicate outside) preserves distinct row warnings.
      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      await waitFor(() => {
        expect(screen.getByRole('status')).toHaveTextContent(
          'Resolved 1 of 2 identifiers (1 already in your library). 2 results have scope warnings — review warnings in Identifier Results; no imports were started.',
        );
      });
      expect(screen.getByRole('status')).not.toHaveTextContent(/outside your scope/i);
      expect(screen.getByTestId('scope-warning-chip-0')).toHaveTextContent('Not confirmed in GROUP_A scope');
      expect(within(screen.getByTestId('scope-warning-row-0')).getByRole('alert')).toHaveTextContent(unconfirmedMessage);
      expect(screen.getByTestId('scope-warning-chip-1')).toHaveTextContent('Outside GROUP_A scope');
      expect(within(screen.getByTestId('scope-warning-row-1')).getByRole('alert')).toHaveTextContent(outsideMessage);

      // Mixed Import (imported unconfirmed + duplicate outside) keeps the summary neutral and row details intact.
      await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));
      await waitFor(() => {
        expect(screen.getByRole('status')).toHaveTextContent(
          'Started 1 import job; 1 identifier is already in your library. 2 results have scope warnings — review warnings in Identifier Results; progress remains visible in PDF Jobs.',
        );
      });
      expect(screen.getByRole('status')).not.toHaveTextContent(/outside your scope/i);
      expect(screen.getByTestId('scope-warning-chip-0')).toHaveTextContent('Not confirmed in GROUP_A scope');
      expect(within(screen.getByTestId('scope-warning-row-0')).getByRole('alert')).toHaveTextContent(unconfirmedMessage);
      expect(screen.getByTestId('scope-warning-chip-1')).toHaveTextContent('Outside GROUP_A scope');
      expect(within(screen.getByTestId('scope-warning-row-1')).getByRole('alert')).toHaveTextContent(outsideMessage);
    });

    it('keeps mixed-batch import summary wording accurate when imported and duplicate rows have scope warnings', async () => {
      const user = userEvent.setup();
      const warningMessage = (
        'This reference is not in the GROUP_A scope (currently in: GROUP_B).'
      );
      stubRoutedFetch([
        {
          imported_count: 1,
          results: [
            {
              identifier: 'PMID:1001',
              normalized_identifier: 'PMID:1001',
              status: 'imported',
              message: 'Import queued for background processing.',
              document_id: 'doc-in-scope',
              job_id: 'job-in-scope',
              filename: 'in-scope.pdf',
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '1001',
                source_md5: SOURCE_MD5,
              },
            },
            {
              identifier: 'PMID:1002',
              normalized_identifier: 'PMID:1002',
              status: 'duplicate',
              message: 'This provider document has already been imported.',
              existing_document_id: 'doc-dup-out',
              filename: 'dup-out-of-scope.pdf',
              scope_warning: {
                code: 'not_in_corpus',
                label: 'Not in GROUP_A scope',
                message: warningMessage,
                member_groups: ['GROUP_B'],
              },
              source_provenance: {
                provider: 'abc_literature',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: '1002',
                source_md5: SOURCE_MD5,
              },
            },
            {
              identifier: 'PMID:1003',
              normalized_identifier: 'PMID:1003',
              status: 'error',
              error_code: 'document_source_no_source_artifact',
              message: 'No source PDF artifact is available for this reference',
              scope_warning: {
                code: 'not_in_corpus',
                label: 'Not in GROUP_A scope',
                message: warningMessage,
                member_groups: ['GROUP_B'],
              },
            },
          ],
        },
      ]);

      render(<AddLiteraturePage />);
      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:1001\nPMID:1002\nPMID:1003' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));

      await waitFor(() => {
        expect(screen.getByRole('status')).toHaveTextContent(
          'Started 1 import job; 1 identifier is already in your library. 2 results have scope warnings — review warnings in Identifier Results; progress remains visible in PDF Jobs.',
        );
      });
      expect(screen.queryByTestId('scope-warning-chip-0')).not.toBeInTheDocument();
      expect(screen.getByTestId('scope-warning-chip-1')).toHaveTextContent('Not in GROUP_A scope');
      expect(screen.getByTestId('scope-warning-chip-2')).toHaveTextContent('Not in GROUP_A scope');
    });
  });

  describe('reference deep-link query params', () => {
    it('pre-populates repeated and comma-separated ?reference= params and auto-triggers Resolve once', async () => {
      window.history.pushState(
        {},
        '',
        '/weaviate/add-literature?reference=AGRKB:1,AGRKB:2&reference=PMID:3&reference=agrkb:1',
      );
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [
              {
                identifier: 'AGRKB:1',
                normalized_identifier: 'AGRKB:1',
                status: 'resolved',
                message: 'Ready to import.',
                filename: 'paper-1.pdf',
              },
              {
                identifier: 'AGRKB:2',
                normalized_identifier: 'AGRKB:2',
                status: 'resolved',
                message: 'Ready to import.',
                filename: 'paper-2.pdf',
              },
              {
                identifier: 'PMID:3',
                normalized_identifier: 'PMID:3',
                status: 'resolved',
                message: 'Ready to import.',
                filename: 'paper-3.pdf',
              },
            ],
          },
        ],
        {
          ...defaultProviderConfiguration,
          import_batch_limit: 10,
        },
      );

      const { rerender } = render(<AddLiteraturePage />);

      await waitFor(() => {
        expect(screen.getByLabelText('Source identifiers')).toHaveValue(
          'AGRKB:1\nAGRKB:2\nPMID:3',
        );
      });
      expect(await screen.findByText('paper-1.pdf')).toBeInTheDocument();
      expect(screen.getByText('paper-2.pdf')).toBeInTheDocument();
      expect(screen.getByText('paper-3.pdf')).toBeInTheDocument();

      // Re-rendering must not trigger a second resolve request.
      rerender(<AddLiteraturePage />);
      await act(async () => undefined);

      const resolveCalls = vi
        .mocked(global.fetch)
        .mock.calls.filter(([url]) => String(url).endsWith('/api/weaviate/documents/resolve/source-identifiers'));
      expect(resolveCalls).toHaveLength(1);
      expect(JSON.parse(String(resolveCalls[0]?.[1]?.body))).toEqual({
        identifiers: 'AGRKB:1\nAGRKB:2\nPMID:3',
      });
    });

    it('enforces the backend-configured import_batch_limit with a clear warning when exceeded', async () => {
      window.history.pushState(
        {},
        '',
        '/weaviate/add-literature?reference=AGRKB:1,AGRKB:2,AGRKB:3,AGRKB:4',
      );
      stubRoutedFetch(
        [
          {
            imported_count: 0,
            results: [
              {
                identifier: 'AGRKB:1',
                normalized_identifier: 'AGRKB:1',
                status: 'resolved',
                message: 'Ready to import.',
                filename: 'paper-1.pdf',
              },
              {
                identifier: 'AGRKB:2',
                normalized_identifier: 'AGRKB:2',
                status: 'resolved',
                message: 'Ready to import.',
                filename: 'paper-2.pdf',
              },
            ],
          },
        ],
        {
          ...defaultProviderConfiguration,
          import_batch_limit: 2,
        },
      );

      render(<AddLiteraturePage />);

      await waitFor(() => {
        expect(screen.getByLabelText('Source identifiers')).toHaveValue('AGRKB:1\nAGRKB:2');
      });
      expect(
        await screen.findByText(/exceeds the batch limit of 2.*skipped 2: AGRKB:3, AGRKB:4/i),
      ).toBeInTheDocument();
      expect(await screen.findByText('paper-2.pdf')).toBeInTheDocument();

      const resolveCalls = vi
        .mocked(global.fetch)
        .mock.calls.filter(([url]) => String(url).endsWith('/api/weaviate/documents/resolve/source-identifiers'));
      expect(resolveCalls).toHaveLength(1);
      expect(JSON.parse(String(resolveCalls[0]?.[1]?.body))).toEqual({
        identifiers: 'AGRKB:1\nAGRKB:2',
      });
    });

    it('surfaces a retryable config error and skips auto-resolve when source-provider fails, then resolves after Try again', async () => {
      const user = userEvent.setup();
      window.history.pushState(
        {},
        '',
        '/weaviate/add-literature?reference=AGRKB:1,AGRKB:2,AGRKB:3',
      );
      let configAttempt = 0;
      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith('/api/weaviate/documents/source-provider')) {
          configAttempt += 1;
          if (configAttempt === 1) {
            return new Response(null, { status: 500 });
          }
          return okJson({
            ...defaultProviderConfiguration,
            import_batch_limit: 2,
          });
        }
        if (url.includes('/api/weaviate/pdf-jobs')) {
          return okJson(emptyPdfJobsResponse);
        }
        if (url.endsWith('/api/weaviate/documents/resolve/source-identifiers')) {
          return okJson({
            imported_count: 0,
            results: [
              {
                identifier: 'AGRKB:1',
                normalized_identifier: 'AGRKB:1',
                status: 'resolved',
                message: 'Ready to import.',
                filename: 'paper-retry-1.pdf',
              },
              {
                identifier: 'AGRKB:2',
                normalized_identifier: 'AGRKB:2',
                status: 'resolved',
                message: 'Ready to import.',
                filename: 'paper-retry-2.pdf',
              },
            ],
          });
        }
        throw new Error(`Unexpected fetch URL: ${url}`);
      }));

      render(<AddLiteraturePage />);

      expect(
        await screen.findByText(/Could not load document-source settings to resolve the linked references/i),
      ).toBeInTheDocument();
      const resolveCallsBeforeRetry = vi
        .mocked(global.fetch)
        .mock.calls.filter(([url]) => String(url).endsWith('/api/weaviate/documents/resolve/source-identifiers'));
      expect(resolveCallsBeforeRetry).toHaveLength(0);

      await user.click(screen.getByRole('button', { name: 'Try again' }));

      await waitFor(() => {
        expect(screen.getByLabelText('Source identifiers')).toHaveValue('AGRKB:1\nAGRKB:2');
      });
      expect(
        await screen.findByText(/exceeds the batch limit of 2.*skipped 1: AGRKB:3/i),
      ).toBeInTheDocument();
      expect(await screen.findByText('paper-retry-1.pdf')).toBeInTheDocument();

      const resolveCallsAfterRetry = vi
        .mocked(global.fetch)
        .mock.calls.filter(([url]) => String(url).endsWith('/api/weaviate/documents/resolve/source-identifiers'));
      expect(resolveCallsAfterRetry).toHaveLength(1);
    });

    it('does not overwrite manual curator input when a delayed source-provider response completes on a deep-link URL', async () => {
      window.history.pushState({}, '', '/weaviate/add-literature?reference=AGRKB:1');

      let resolveProviderConfig!: (response: Response) => void;
      const deferredProviderConfig = new Promise<Response>((resolve) => {
        resolveProviderConfig = resolve;
      });

      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith('/api/weaviate/documents/source-provider')) {
          return deferredProviderConfig;
        }
        if (url.includes('/api/weaviate/pdf-jobs')) {
          return okJson(emptyPdfJobsResponse);
        }
        throw new Error(`Unexpected fetch URL: ${url}`);
      }));

      render(<AddLiteraturePage />);

      // Curator types their own identifier before /source-provider returns.
      const input = screen.getByLabelText('Source identifiers');
      fireEvent.change(input, { target: { value: 'PMID:99999999' } });
      expect(input).toHaveValue('PMID:99999999');

      await act(async () => {
        resolveProviderConfig(
          okJson({
            ...defaultProviderConfiguration,
            import_batch_limit: 10,
          }),
        );
        await Promise.resolve();
      });

      expect(screen.getByLabelText('Source identifiers')).toHaveValue('PMID:99999999');
      const resolveCalls = vi
        .mocked(global.fetch)
        .mock.calls.filter(([url]) => String(url).endsWith('/api/weaviate/documents/resolve/source-identifiers'));
      expect(resolveCalls).toHaveLength(0);
    });
  });

  describe('Duplicate visibility, layout-accurate copy, and results update feedback', () => {
    it('calls out already-in-library duplicates clearly on Resolve and Import without misleading "below" wording', async () => {
      const user = userEvent.setup();
      stubRoutedFetch([{
        imported_count: 0,
        results: [
          {
            identifier: 'PMID:23970418',
            normalized_identifier: 'PMID:23970418',
            status: 'duplicate',
            message: 'This provider document has already been imported.',
            existing_document_id: 'doc-existing-42',
            filename: 'existing-paper.pdf',
          },
        ],
      }]);

      render(<AddLiteraturePage />);
      const resultsColumn = screen.getByTestId('add-literature-results-column');
      expect(resultsColumn).toHaveAttribute('data-results-revision', '0');

      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:23970418' },
      });
      await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));

      const statusAlert = await screen.findByRole('status');
      expect(statusAlert).toHaveTextContent(
        '1 identifier is already in your library — open it or review details in Identifier Results.',
      );
      expect(statusAlert.textContent).not.toMatch(/\bbelow\b/i);
      expect(statusAlert).toHaveClass('MuiAlert-colorInfo');
      expect(resultsColumn).toHaveAttribute('data-results-revision', '1');
    });

    it('calls out duplicates in Resolve feedback and reports mixed imported + duplicate counts without "below"', async () => {
      const user = userEvent.setup();
      stubRoutedFetch([
        {
          imported_count: 0,
          results: [
            {
              identifier: 'PMID:111',
              normalized_identifier: 'PMID:111',
              status: 'resolved',
              message: 'Ready to import.',
              filename: 'new-paper.pdf',
            },
            {
              identifier: 'PMID:222',
              normalized_identifier: 'PMID:222',
              status: 'duplicate',
              message: 'Already in library.',
              existing_document_id: 'doc-222',
              filename: 'old-paper.pdf',
            },
          ],
        },
        {
          imported_count: 1,
          results: [
            {
              identifier: 'PMID:111',
              normalized_identifier: 'PMID:111',
              status: 'imported',
              message: 'Import queued.',
              document_id: 'doc-111',
              job_id: 'job-111',
              filename: 'new-paper.pdf',
            },
            {
              identifier: 'PMID:222',
              normalized_identifier: 'PMID:222',
              status: 'duplicate',
              message: 'Already in library.',
              existing_document_id: 'doc-222',
              filename: 'old-paper.pdf',
            },
          ],
        },
      ]);

      render(<AddLiteraturePage />);
      fireEvent.change(screen.getByLabelText('Source identifiers'), {
        target: { value: 'PMID:111\nPMID:222' },
      });

      await user.click(screen.getByRole('button', { name: 'Resolve' }));
      const resolveAlert = await screen.findByRole('status');
      expect(resolveAlert).toHaveTextContent(
        'Resolved 1 of 2 identifiers (1 already in your library). Open existing papers or review details in Identifier Results; no imports were started.',
      );
      expect(resolveAlert.textContent).not.toMatch(/\bbelow\b/i);

      await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));
      await waitFor(() => {
        expect(screen.getByRole('status')).toHaveTextContent(
          'Started 1 import job; 1 identifier is already in your library. Progress remains visible in PDF Jobs, and existing papers can be opened from Identifier Results.',
        );
      });
      expect(screen.getByRole('status').textContent).not.toMatch(/\bbelow\b/i);
    });

    it('scrolls results into view on stacked viewports (respecting reduced motion), but not on wide desktop viewports', async () => {
      const user = userEvent.setup();
      const scrollIntoViewMock = vi.fn();
      const originalScrollIntoView = Element.prototype.scrollIntoView;
      Element.prototype.scrollIntoView = scrollIntoViewMock;

      let matchesStacked = false;
      let prefersReducedMotion = false;
      const originalMatchMedia = window.matchMedia;
      Object.defineProperty(window, 'matchMedia', {
        configurable: true,
        writable: true,
        value: vi.fn((query: string) => ({
          matches: query.includes('prefers-reduced-motion') ? prefersReducedMotion : matchesStacked,
          media: query,
          onchange: null,
          addListener: vi.fn(),
          removeListener: vi.fn(),
          addEventListener: vi.fn(),
          removeEventListener: vi.fn(),
          dispatchEvent: vi.fn(),
        })),
      });

      try {
        stubRoutedFetch([defaultImportResponse, defaultImportResponse, defaultImportResponse]);
        render(<AddLiteraturePage />);

        fireEvent.change(screen.getByLabelText('Source identifiers'), {
          target: { value: 'PMID:23970418' },
        });
        await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));
        await waitFor(() => {
          expect(screen.getByTestId('add-literature-results-column')).toHaveAttribute('data-results-revision', '1');
        });
        expect(scrollIntoViewMock).not.toHaveBeenCalled();

        matchesStacked = true;
        await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));
        await waitFor(() => {
          expect(screen.getByTestId('add-literature-results-column')).toHaveAttribute('data-results-revision', '2');
        });
        expect(scrollIntoViewMock).toHaveBeenLastCalledWith({ behavior: 'smooth', block: 'nearest' });

        prefersReducedMotion = true;
        await user.click(screen.getByRole('button', { name: 'Resolve and Import' }));
        await waitFor(() => {
          expect(screen.getByTestId('add-literature-results-column')).toHaveAttribute('data-results-revision', '3');
        });
        expect(scrollIntoViewMock).toHaveBeenLastCalledWith({ behavior: 'auto', block: 'nearest' });
      } finally {
        Element.prototype.scrollIntoView = originalScrollIntoView;
        Object.defineProperty(window, 'matchMedia', {
          configurable: true,
          writable: true,
          value: originalMatchMedia,
        });
      }
    });
  });
});
