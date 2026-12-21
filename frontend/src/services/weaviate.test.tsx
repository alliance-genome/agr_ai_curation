import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import fileListingFixture from '@/test/fixtures/supplements/file_listing.json';
import { PaperSourceFilesContractError } from '@/features/documents/paperSourceFiles';
import {
  ACTIVE_PDF_JOB_STATUSES,
  AddDocumentSourceFilesError,
  ApiHttpError,
  AuthenticationError,
  DocumentFileRemovalContractError,
  DocumentFileRemovalError,
  UploadDocumentSupplementError,
  addDocumentSourceFiles,
  checkDocumentFileRemoval,
  fetchActivePdfJobsForDocument,
  broadcastDocumentReferenceChanged,
  fetchDocumentList,
  fetchSupplementUploadOptions,
  findLibraryDocumentReference,
  linkLibraryDocumentReference,
  subscribeDocumentReferenceChanged,
  unlinkLibraryDocumentReference,
  uploadDocumentSupplement,
  fetchDocumentSourceFiles,
  fetchDocumentSourceProviderConfiguration,
  lookupDocumentByReference,
  fetchPdfJob,
  fetchPdfJobs,
  importSourceIdentifiers,
  isActivePdfJobStatus,
  removeDocumentFile,
  resolveSourceIdentifiers,
  resumePdfJob,
  SourceIdentifierImportError,
  useDocument,
  useDocumentChunks,
  useWeaviateSettings,
  useDeleteDocument,
  useReembedDocument,
  useUpdateEmbeddingSettings,
  useUpdateChunkingStrategy,
  useWeaviateHealth,
  normalizeDocumentListResponse,
  normalizeDocumentDetailResponse,
  type ChosenSupplementInput,
  type OperationResult,
} from './weaviate';
import { logger } from './logger';

// Mock fetch globally
const mockFetch = vi.fn();
global.fetch = mockFetch;

const createWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  const QueryClientTestWrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );

  return QueryClientTestWrapper;
};

describe('weaviate service', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('keeps a cookie-safe return URL on 401 when the path exceeds the session limit', async () => {
    vi.stubGlobal('__APP_RUNTIME_CONFIG__', {
      VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS: '64',
      VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS: '4',
    });
    vi.stubGlobal('location', { pathname: '/open', search: '?id=1', hash: '#page', href: '' });
    vi.resetModules();
    try {
      const service = await import('./weaviate');
      sessionStorage.setItem('intendedPath', '/old');
      mockFetch.mockResolvedValueOnce({ ok: false, status: 401 });

      await expect(service.fetchApi('/documents')).rejects.toBeInstanceOf(service.AuthenticationError);
      expect(sessionStorage.getItem('intendedPath')).toBeNull();
      expect(window.location.href).toBe('/api/auth/login?return_to=%2Fopen%3Fid%3D1%23page');
    } finally {
      sessionStorage.removeItem('intendedPath');
      vi.unstubAllGlobals();
      vi.resetModules();
    }
  });

  describe('document-source identifier contracts', () => {
    it('posts resolve requests and normalizes canonical statuses and artifact provenance', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          imported_count: 0,
          results: [
            {
              identifier: 'SOURCE:1',
              normalized_identifier: 'SOURCE:1',
              status: 'resolved',
              message: 'Ready.',
              source_provenance: {
                provider: 'example_source',
                viewer_mode: 'local_pdf',
                pdf_artifact_id: 'pdf-1',
                converted_artifact_id: 'text-1',
                source_md5: 'abc',
              },
            },
            {
              identifier: 'SOURCE:2',
              status: 'error',
              error_code: 'document_source_access_denied',
              message: 'Denied.',
            },
          ],
        }),
      });

      await expect(resolveSourceIdentifiers('SOURCE:1\nSOURCE:2')).resolves.toEqual({
        importedCount: 0,
        results: [
          expect.objectContaining({
            identifier: 'SOURCE:1',
            status: 'resolved',
            source: {
              provider: 'example_source',
              viewerMode: 'local_pdf',
              pdfArtifactId: 'pdf-1',
              convertedArtifactId: 'text-1',
              sourceMd5: 'abc',
            },
          }),
          expect.objectContaining({ identifier: 'SOURCE:2', status: 'access_denied' }),
        ],
      });
      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/resolve/source-identifiers',
        {
          method: 'POST',
          credentials: 'include',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ identifiers: 'SOURCE:1\nSOURCE:2' }),
        },
      );
    });

    it('normalizes valid optional scope_warning payloads and rejects malformed non-null warnings', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          imported_count: 0,
          results: [
            {
              identifier: 'SOURCE:1',
              normalized_identifier: 'SOURCE:1',
              status: 'resolved',
              message: 'Ready to import.',
              scope_warning: {
                code: 'outside_corpus',
                label: 'Outside GROUP_A scope',
                message: 'This reference is marked outside the GROUP_A scope (currently in: GROUP_B).',
                member_groups: ['GROUP_B'],
              },
            },
            {
              identifier: 'SOURCE:2',
              normalized_identifier: 'SOURCE:2',
              status: 'resolved',
              message: 'Ready to import.',
              scope_warning: null,
            },
          ],
        }),
      });

      const response = await resolveSourceIdentifiers('SOURCE:1\nSOURCE:2');

      expect(response.results[0]?.scopeWarning).toEqual({
        code: 'outside_corpus',
        label: 'Outside GROUP_A scope',
        message: 'This reference is marked outside the GROUP_A scope (currently in: GROUP_B).',
        memberGroups: ['GROUP_B'],
      });
      expect(response.results[1]?.scopeWarning).toBeUndefined();

      for (const badWarning of [
        'not-an-object',
        { code: 'not_in_corpus', message: 'Missing label.' },
        { label: 'Outside scope', message: 'Missing code.' },
        { code: 'not_in_corpus', label: 'Outside scope' },
        { code: 'not_in_corpus', label: '   ', message: 'Blank label.' },
        { code: 'not_in_corpus', label: 'Outside scope', message: 'Bad groups.', member_groups: 'GROUP_B' },
        { code: 'not_in_corpus', label: 'Outside scope', message: 'Blank group.', member_groups: ['GROUP_B', ''] },
      ]) {
        mockFetch.mockResolvedValueOnce({
          ok: true,
          json: async () => ({
            imported_count: 0,
            results: [
              {
                identifier: 'SOURCE:BAD',
                status: 'resolved',
                message: 'Ready to import.',
                scope_warning: badWarning,
              },
            ],
          }),
        });
        await expect(resolveSourceIdentifiers('SOURCE:BAD')).rejects.toThrow(
          /Document-source scope_warning/,
        );
      }
    });

    it('rejects malformed successful response envelopes and result contracts', async () => {
      mockFetch
        .mockResolvedValueOnce({ ok: true, json: async () => ({ imported_count: 0 }) })
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({
            imported_count: 0,
            results: [{ identifier: 'SOURCE:1', status: 'resolved' }],
          }),
        })
        .mockResolvedValueOnce({
          ok: true,
          json: async () => { throw new SyntaxError('bad json'); },
        });

      await expect(resolveSourceIdentifiers('SOURCE:1')).rejects.toThrow(
        'Document-source response is missing required batch fields.',
      );
      await expect(resolveSourceIdentifiers('SOURCE:1')).rejects.toThrow(
        'Document-source result is missing its required message.',
      );
      await expect(resolveSourceIdentifiers('SOURCE:1')).rejects.toThrow('bad json');
    });

    it('posts imports and rejects obsolete short errors and referencefile provenance aliases', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          imported_count: 1,
          results: [
            {
              identifier: 'SOURCE:1',
              status: 'imported',
              message: 'Queued.',
              source_provenance: {
                provider: 'example_source',
                viewer_mode: 'local_pdf',
                pdf_referencefile_id: 'legacy-pdf',
                converted_referencefile_id: 'legacy-text',
              },
            },
            ...[
              'access_denied',
              'provider_unavailable',
              'conversion_running',
              'conversion_failed',
              'ambiguous_match',
              'no_source_artifact',
              'no_converted_text',
            ].map((errorCode, index) => ({
              identifier: `SOURCE:${index + 2}`,
              status: 'error',
              error_code: errorCode,
              message: 'Legacy alias.',
            })),
          ],
        }),
      });

      const result = await importSourceIdentifiers('SOURCE:1,SOURCE:2');

      expect(result.importedCount).toBe(1);
      expect(result.results[0].source).toBeUndefined();
      expect(result.results.slice(1).map(({ status }) => status)).toEqual(
        Array.from({ length: 7 }, () => 'invalid'),
      );
      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/import/source-identifiers',
        expect.objectContaining({ body: JSON.stringify({ identifiers: 'SOURCE:1,SOURCE:2' }) }),
      );
    });

    it('normalizes configured provider presentation from the shared metadata endpoint', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          provider: 'example_source',
          import_enabled: true,
          presentation: {
            display_label: 'Example Source',
            identifier_help_label: 'Use example source IDs.',
            identifier_examples: ['SOURCE:1', 'SOURCE:2'],
          },
        }),
      });

      await expect(fetchDocumentSourceProviderConfiguration()).resolves.toEqual({
        provider: 'example_source',
        importEnabled: true,
        presentation: {
          displayLabel: 'Example Source',
          referenceLabelPriority: null,
          identifierHelpLabel: 'Use example source IDs.',
          identifierExamples: ['SOURCE:1', 'SOURCE:2'],
        },
      });
      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/source-provider',
        expect.objectContaining({ credentials: 'include' }),
      );
    });

    it('preserves optional short_label on configured provider presentation metadata', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          provider: 'example_source',
          import_enabled: true,
          presentation: {
            display_label: 'Example Source',
            short_label: 'EXS',
          },
        }),
      });

      await expect(fetchDocumentSourceProviderConfiguration()).resolves.toEqual({
        provider: 'example_source',
        importEnabled: true,
        presentation: {
          displayLabel: 'Example Source',
          shortLabel: 'EXS',
          referenceLabelPriority: null,
        },
      });
    });

    it('posts exact supplement files to addDocumentSourceFiles and returns the accepted 202 job', async () => {
      const acceptedJob = {
        job_id: 'job-add-1',
        document_id: 'doc-1',
        user_id: 7,
        filename: 'paper.pdf',
        status: 'pending',
        progress_percentage: 0,
        cancel_requested: false,
        metadata: { job_kind: 'supplement_add' },
        created_at: '2026-11-24T12:00:00Z',
        updated_at: '2026-11-24T12:00:00Z',
      };
      mockFetch.mockResolvedValueOnce({
        ok: true,
        status: 202,
        json: async () => acceptedJob,
      });

      const controller = new AbortController();
      await expect(
        addDocumentSourceFiles(
          'doc-1',
          {
            files: [
              {
                provider_file_id: '20',
                md5: 'original-md5-20',
                converted_md5: 'converted-md5-20',
              },
              {
                provider_file_id: '22',
                md5: null,
                converted_md5: 'converted-md5-22',
              },
              {
                provider_file_id: '40',
                md5: 'original-md5-40',
                converted_md5: null,
              },
            ],
          },
          { signal: controller.signal },
        ),
      ).resolves.toEqual(acceptedJob);

      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/doc-1/files',
        expect.objectContaining({
          method: 'POST',
          credentials: 'include',
          signal: controller.signal,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            files: [
              {
                provider_file_id: '20',
                md5: 'original-md5-20',
                converted_md5: 'converted-md5-20',
              },
              {
                provider_file_id: '22',
                md5: null,
                converted_md5: 'converted-md5-22',
              },
              {
                provider_file_id: '40',
                md5: 'original-md5-40',
                converted_md5: null,
              },
            ],
          }),
        }),
      );
    });

    it('preserves structured HTTP status, code, and limit_value on addDocumentSourceFiles refusals', async () => {
      const cases = [
        {
          status: 422,
          payload: { detail: { error: 'paper_file_limit', limit_value: 20 } },
          expected: { httpStatus: 422, code: 'paper_file_limit', limitValue: 20 },
        },
        {
          status: 409,
          payload: { detail: { error: 'import_in_progress' } },
          expected: { httpStatus: 409, code: 'import_in_progress', limitValue: null },
        },
        {
          status: 409,
          payload: { detail: { error: 'file_removal_unfinished' } },
          expected: { httpStatus: 409, code: 'file_removal_unfinished', limitValue: null },
        },
        {
          status: 409,
          payload: { detail: { error: 'document_source_curator_token_unavailable' } },
          expected: { httpStatus: 409, code: 'document_source_curator_token_unavailable', limitValue: null },
        },
        {
          status: 503,
          payload: { detail: { error: 'document_source_import_disabled' } },
          expected: { httpStatus: 503, code: 'document_source_import_disabled', limitValue: null },
        },
        {
          status: 503,
          payload: {
            detail: {
              error: 'document_source_curator_token_unavailable',
              message: 'Document-source authentication is unavailable.',
            },
          },
          expected: { httpStatus: 503, code: 'document_source_curator_token_unavailable', limitValue: null },
        },
      ];

      for (const testCase of cases) {
        mockFetch.mockResolvedValueOnce({
          ok: false,
          status: testCase.status,
          json: async () => testCase.payload,
        });

        let caught: unknown = null;
        try {
          await addDocumentSourceFiles('doc-1', {
            files: [{ provider_file_id: '20', md5: 'm1', converted_md5: 'c1' }],
          });
        } catch (error) {
          caught = error;
        }
        expect(caught).toBeInstanceOf(AddDocumentSourceFilesError);
        const refusal = caught as AddDocumentSourceFilesError;
        expect(refusal.httpStatus).toBe(testCase.expected.httpStatus);
        expect(refusal.code).toBe(testCase.expected.code);
        expect(refusal.limitValue).toBe(testCase.expected.limitValue);
      }
    });

    it('raises AuthenticationError aligned with fetchApi on 401 and rejects malformed 202 job payloads from addDocumentSourceFiles', async () => {
      mockFetch
        .mockResolvedValueOnce({ ok: false, status: 401, json: async () => ({ detail: 'Unauthorized' }) })
        .mockResolvedValueOnce({ ok: true, status: 202, json: async () => ({ unexpected: true }) });

      await expect(
        addDocumentSourceFiles('doc-1', {
          files: [{ provider_file_id: '20', md5: 'm1', converted_md5: 'c1' }],
        }),
      ).rejects.toThrow(new AuthenticationError('Session expired - redirecting to login'));
      await expect(
        addDocumentSourceFiles('doc-1', {
          files: [{ provider_file_id: '20', md5: 'm1', converted_md5: 'c1' }],
        }),
      ).rejects.toThrow('Add files response is missing required job fields.');
    });

    it('paginates across all active jobs in fetchActivePdfJobsForDocument, preserves ApiHttpError status on fetchPdfJob, and forwards AbortSignal', async () => {
      expect(ACTIVE_PDF_JOB_STATUSES).toEqual(['pending', 'running', 'paused', 'cancel_requested']);
      expect(isActivePdfJobStatus('pending')).toBe(true);
      expect(isActivePdfJobStatus('running')).toBe(true);
      expect(isActivePdfJobStatus('paused')).toBe(true);
      expect(isActivePdfJobStatus('cancel_requested')).toBe(true);
      expect(isActivePdfJobStatus('completed')).toBe(false);
      expect(isActivePdfJobStatus('failed')).toBe(false);
      expect(isActivePdfJobStatus('cancelled')).toBe(false);

      const otherJob = {
        job_id: 'job-other',
        document_id: 'doc-b',
        user_id: 7,
        status: 'running',
        progress_percentage: 20,
        cancel_requested: false,
        created_at: '2026-11-24T12:00:00Z',
        updated_at: '2026-11-24T12:01:00Z',
      };
      const targetJobOnPage2 = {
        ...otherJob,
        job_id: 'job-target-page2',
        document_id: 'doc-a',
      };
      mockFetch
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({ jobs: [otherJob], total: 2, limit: 1, offset: 0 }),
        })
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({ jobs: [targetJobOnPage2], total: 2, limit: 1, offset: 1 }),
        })
        .mockResolvedValueOnce({
          ok: true,
          json: async () => targetJobOnPage2,
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 404,
          json: async () => ({ detail: 'PDF job missing not found' }),
        });

      const controller = new AbortController();
      const activeForDocA = await fetchActivePdfJobsForDocument('doc-a', {
        pageSize: 1,
        signal: controller.signal,
      });
      expect(activeForDocA).toEqual([targetJobOnPage2]);
      expect(mockFetch).toHaveBeenNthCalledWith(
        1,
        '/api/weaviate/pdf-jobs?status=pending&status=running&status=paused&status=cancel_requested&document_id=doc-a&limit=1',
        expect.objectContaining({ signal: controller.signal }),
      );
      expect(mockFetch).toHaveBeenNthCalledWith(
        2,
        '/api/weaviate/pdf-jobs?status=pending&status=running&status=paused&status=cancel_requested&document_id=doc-a&limit=1&offset=1',
        expect.objectContaining({ signal: controller.signal }),
      );

      await expect(fetchPdfJob('job-target-page2', { signal: controller.signal })).resolves.toEqual(
        targetJobOnPage2,
      );
      expect(mockFetch).toHaveBeenNthCalledWith(
        3,
        '/api/weaviate/pdf-jobs/job-target-page2',
        expect.objectContaining({ signal: controller.signal }),
      );

      let caught: unknown = null;
      try {
        await fetchPdfJob('missing');
      } catch (error) {
        caught = error;
      }
      expect(caught).toBeInstanceOf(ApiHttpError);
      expect((caught as ApiHttpError).httpStatus).toBe(404);

      // resumePdfJob calls POST /resume and maps status outcomes without redirecting on 401.
      const resumedSnapshot = {
        ...otherJob,
        job_id: 'job-paused-1',
        status: 'pending' as const,
        message: 'Resuming supplement wait',
      };
      mockFetch
        .mockResolvedValueOnce({ ok: true, status: 200, json: async () => resumedSnapshot })
        .mockResolvedValueOnce({
          ok: false,
          status: 401,
          json: async () => ({ detail: 'Sign in to resume this supplement wait.' }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 409,
          json: async () => ({ detail: 'The supplement wait has expired.' }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 404,
          json: async () => ({ detail: 'PDF job not found' }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 503,
          json: async () => ({ detail: { error: 'document_source_import_disabled' } }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 502,
          json: async () => ({ detail: 'Bad gateway' }),
        });

      const originalHref = window.location.href;
      expect(await resumePdfJob('job-paused-1')).toEqual({ kind: 'resumed', job: resumedSnapshot });
      expect(await resumePdfJob('job-paused-1')).toEqual({
        kind: 'unauthorized',
        message: 'Sign in to resume this supplement wait.',
      });
      expect(window.location.href).toBe(originalHref);
      expect(await resumePdfJob('job-paused-1')).toEqual({
        kind: 'conflict',
        message: 'The supplement wait has expired.',
      });
      expect(await resumePdfJob('job-paused-1')).toEqual({
        kind: 'not_found',
        message: 'PDF job not found',
      });
      expect(await resumePdfJob('job-paused-1')).toEqual({
        kind: 'import_disabled',
        message: 'HTTP 503',
      });
      expect(await resumePdfJob('job-paused-1')).toEqual({
        kind: 'transient_error',
        status: 502,
        message: 'Bad gateway',
      });

      // fetchPdfJobs forwards document_id and preserves the server payload's total.
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({ jobs: [otherJob], total: 75, limit: 50, offset: 0 }),
      });
      const rawPage = await fetchPdfJobs({ status: ['running'], documentId: 'doc-b', limit: 50 });
      expect(mockFetch).toHaveBeenLastCalledWith(
        '/api/weaviate/pdf-jobs?status=running&document_id=doc-b&limit=50',
        expect.any(Object),
      );
      expect(rawPage.total).toBe(75);
      expect(rawPage.jobs).toEqual([otherJob]);
    });

    it('fetches and parses identifier file listings from /document-sources/files', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => fileListingFixture,
      });

      const controller = new AbortController();
      const result = await fetchDocumentSourceFiles('PMID:23970418', controller.signal);

      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/document-sources/files?identifier=PMID%3A23970418',
        {
          credentials: 'include',
          signal: controller.signal,
        },
      );
      expect(result.kind).toBe('listing');
      if (result.kind === 'listing') {
        expect(result.listing.main_status).toBe('ready');
        expect(result.listing.existing_document_id).toBeNull();
        expect(result.listing.not_shown_count).toBe(2);
        expect(result.listing.duplicate_copies_count).toBe(1);
        expect(result.listing.files).toHaveLength(6);
        const tickable = result.listing.files[1];
        expect(tickable?.recognized).toBe(true);
        if (tickable?.recognized) {
          expect(tickable.md5).toBe('original-md5-20');
          expect(tickable.converted_md5).toBe('converted-md5-20');
        }
      }
    });

    it('maps structured /document-sources/files refusals and rejects unknown errors or bad shapes', async () => {
      mockFetch
        .mockResolvedValueOnce({
          ok: false,
          status: 409,
          json: async () => ({ detail: { error: 'document_source_curator_token_unavailable' } }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 503,
          json: async () => ({ detail: { error: 'document_source_curator_token_unavailable' } }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 500,
          json: async () => ({ detail: { error: 'file_listing_failed' } }),
        })
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ ...fileListingFixture, files: 'bad' }),
        });

      await expect(fetchDocumentSourceFiles('PMID:1')).resolves.toEqual({
        kind: 'refused',
        code: 'document_source_curator_token_unavailable',
        httpStatus: 409,
      });
      await expect(fetchDocumentSourceFiles('PMID:1')).resolves.toEqual({
        kind: 'refused',
        code: 'document_source_curator_token_unavailable',
        httpStatus: 503,
      });
      await expect(fetchDocumentSourceFiles('PMID:1')).rejects.toThrow(
        'Failed to list the paper\'s files in the provider (500)',
      );
      await expect(fetchDocumentSourceFiles('PMID:1')).rejects.toThrow(
        PaperSourceFilesContractError,
      );
    });

    it('serializes only the exact I6 fields when supplements are non-empty and omits supplements when empty', async () => {
      mockFetch
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({ imported_count: 1, results: [] }),
        })
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({ imported_count: 1, results: [] }),
        });

      await importSourceIdentifiers('PMID:101', []);
      expect(mockFetch).toHaveBeenNthCalledWith(
        1,
        '/api/weaviate/documents/import/source-identifiers',
        expect.objectContaining({
          body: JSON.stringify({ identifiers: 'PMID:101' }),
        }),
      );

      const withDisplayName: ChosenSupplementInput = {
        identifier: 'PMID:101',
        provider_file_id: '20',
        md5: 'original-md5-20',
        converted_md5: 'converted-md5-20',
        display_name: 'Made_up_S20',
      };
      await importSourceIdentifiers('PMID:101', [
        withDisplayName,
        {
          identifier: 'PMID:101',
          provider_file_id: '40',
          md5: 'original-md5-40',
          converted_md5: null,
        },
      ]);

      const secondInit = mockFetch.mock.calls[1]?.[1] as { body: string };
      const parsedBody = JSON.parse(secondInit.body) as {
        identifiers: string;
        supplements: Array<Record<string, unknown>>;
      };
      expect(parsedBody).toEqual({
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
      expect(Object.keys(parsedBody.supplements[0]!).sort()).toEqual([
        'converted_md5',
        'identifier',
        'md5',
        'provider_file_id',
      ]);
      expect('display_name' in parsedBody.supplements[0]!).toBe(false);
    });

    it('preserves structured 422/409/503 refusal details and per-row errorCode on source-identifier imports', async () => {
      mockFetch
        .mockResolvedValueOnce({
          ok: false,
          status: 422,
          json: async () => ({ detail: { code: 'paper_file_limit', limit_value: 20 } }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 422,
          json: async () => ({ detail: { code: 'file_not_tickable' } }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 503,
          json: async () => ({
            detail: {
              error: 'document_source_curator_token_unavailable',
              message: 'Document-source authentication is unavailable.',
            },
          }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 503,
          json: async () => ({ detail: 'Document-source import is disabled' }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 503,
          json: async () => ({ detail: { error: 'document_source_import_disabled' } }),
        })
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({
            imported_count: 0,
            results: [
              {
                identifier: 'PMID:101',
                normalized_identifier: 'PMID:101',
                status: 'error',
                error_code: 'file_not_tickable',
                message: 'Refused by backend.',
              },
            ],
          }),
        });

      await expect(importSourceIdentifiers('PMID:101')).rejects.toSatisfy(
        (error: unknown) =>
          error instanceof SourceIdentifierImportError
          && error.status === 422
          && error.code === 'paper_file_limit'
          && error.limitValue === 20,
      );
      await expect(importSourceIdentifiers('PMID:101')).rejects.toSatisfy(
        (error: unknown) =>
          error instanceof SourceIdentifierImportError
          && error.status === 422
          && error.code === 'file_not_tickable'
          && error.limitValue === null,
      );
      await expect(importSourceIdentifiers('PMID:101')).rejects.toSatisfy(
        (error: unknown) =>
          error instanceof SourceIdentifierImportError
          && error.status === 503
          && error.code === 'document_source_curator_token_unavailable',
      );
      await expect(importSourceIdentifiers('PMID:101')).rejects.toSatisfy(
        (error: unknown) =>
          error instanceof SourceIdentifierImportError
          && error.status === 503
          && error.code === 'document_source_import_disabled'
          && error.message === 'Document-source import is disabled',
      );
      await expect(importSourceIdentifiers('PMID:101')).rejects.toSatisfy(
        (error: unknown) =>
          error instanceof SourceIdentifierImportError
          && error.status === 503
          && error.code === 'document_source_import_disabled'
          && error.message === 'Document-source import is disabled.',
      );
      const perRow = await importSourceIdentifiers('PMID:101');
      expect(perRow.results[0]?.errorCode).toBe('file_not_tickable');
    });

    it('calls checkDocumentFileRemoval and validates responses, structured refusals, 409/503 status errors, 401 auth, and contract errors', async () => {
      const docId = '11111111-1111-1111-1111-111111111111';
      const fileId = '22222222-2222-2222-2222-222222222222';
      const removablePayload = {
        document_id: docId,
        file_id: fileId,
        removable: true,
        error: null,
        newest_result_quotes_file: true,
        has_review_session: false,
        review_and_curate_would_refuse: true,
      };
      const quotedPayload = {
        document_id: docId,
        file_id: fileId,
        removable: false,
        error: 'file_quoted_in_review',
        newest_result_quotes_file: false,
        has_review_session: true,
        review_and_curate_would_refuse: false,
        session_ids: ['session-1', 'session-2'],
      };
      mockFetch
        .mockResolvedValueOnce({ ok: true, status: 200, json: async () => removablePayload })
        .mockResolvedValueOnce({ ok: true, status: 200, json: async () => quotedPayload })
        .mockResolvedValueOnce({
          ok: false,
          status: 404,
          json: async () => ({ detail: { error: 'file_not_in_paper' } }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 409,
          json: async () => ({ detail: 'Unstructured lock detail should never leak' }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 503,
          json: async () => ({ detail: 'Unstructured pool detail should never leak' }),
        })
        .mockResolvedValueOnce({ ok: false, status: 401, json: async () => ({ detail: 'Unauthorized' }) })
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ ...removablePayload, file_id: 'other-file' }),
        })
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ unexpected: true }),
        });

      const controller = new AbortController();
      await expect(checkDocumentFileRemoval(docId, fileId, controller.signal)).resolves.toEqual(
        removablePayload,
      );
      expect(mockFetch).toHaveBeenNthCalledWith(
        1,
        `/api/weaviate/documents/${docId}/files/${fileId}/removal-check`,
        {
          method: 'GET',
          credentials: 'include',
          signal: controller.signal,
        },
      );

      await expect(checkDocumentFileRemoval(docId, fileId)).resolves.toEqual(quotedPayload);

      await expect(checkDocumentFileRemoval(docId, fileId)).rejects.toMatchObject({
        name: 'DocumentFileRemovalError',
        httpStatus: 404,
        code: 'file_not_in_paper',
        sessionIds: [],
      });

      let busy409: unknown = null;
      try {
        await checkDocumentFileRemoval(docId, fileId);
      } catch (error) {
        busy409 = error;
      }
      expect(busy409).toBeInstanceOf(DocumentFileRemovalError);
      expect(busy409).toMatchObject({ httpStatus: 409, code: null, sessionIds: [] });
      expect((busy409 as Error).message).not.toContain('Unstructured lock detail');

      let busy503: unknown = null;
      try {
        await checkDocumentFileRemoval(docId, fileId);
      } catch (error) {
        busy503 = error;
      }
      expect(busy503).toBeInstanceOf(DocumentFileRemovalError);
      expect(busy503).toMatchObject({ httpStatus: 503, code: null, sessionIds: [] });
      expect((busy503 as Error).message).not.toContain('Unstructured pool detail');

      await expect(checkDocumentFileRemoval(docId, fileId)).rejects.toThrow(
        new AuthenticationError('Session expired - redirecting to login'),
      );
      await expect(checkDocumentFileRemoval(docId, fileId)).rejects.toThrow(
        DocumentFileRemovalContractError,
      );
      await expect(checkDocumentFileRemoval(docId, fileId)).rejects.toThrow(
        DocumentFileRemovalContractError,
      );
    });

    it('calls removeDocumentFile and validates cleanup_finished true/false, structured refusals, 409/503 busy statuses, 401 auth, and contract errors', async () => {
      const docId = '11111111-1111-1111-1111-111111111111';
      const fileId = '22222222-2222-2222-2222-222222222222';
      const cleanResponse = {
        document_id: docId,
        file_id: fileId,
        removed: true,
        cleanup_finished: true,
        ready_file_count: 1,
      };
      const unfinishedCleanupResponse = {
        document_id: docId,
        file_id: fileId,
        removed: true,
        cleanup_finished: false,
        ready_file_count: 1,
      };
      mockFetch
        .mockResolvedValueOnce({ ok: true, status: 200, json: async () => cleanResponse })
        .mockResolvedValueOnce({ ok: true, status: 200, json: async () => unfinishedCleanupResponse })
        .mockResolvedValueOnce({
          ok: false,
          status: 409,
          json: async () => ({
            detail: { error: 'file_quoted_in_review', session_ids: ['s-1', 's-2'] },
          }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 409,
          json: async () => ({ detail: 'Another operation on this paper is in progress; try again in a moment.' }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 503,
          json: async () => ({ detail: 'The server is busy right now; try removing the file again in a moment.' }),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 404,
          json: async () => ({ detail: { error: 'file_not_in_paper' } }),
        })
        .mockResolvedValueOnce({ ok: false, status: 401, json: async () => ({ detail: 'Unauthorized' }) })
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ ...cleanResponse, removed: false }),
        })
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ ...cleanResponse, document_id: 'other-doc' }),
        });

      const controller = new AbortController();
      await expect(removeDocumentFile(docId, fileId, controller.signal)).resolves.toEqual(
        cleanResponse,
      );
      expect(mockFetch).toHaveBeenNthCalledWith(
        1,
        `/api/weaviate/documents/${docId}/files/${fileId}`,
        {
          method: 'DELETE',
          credentials: 'include',
          signal: controller.signal,
        },
      );

      await expect(removeDocumentFile(docId, fileId)).resolves.toEqual(unfinishedCleanupResponse);

      await expect(removeDocumentFile(docId, fileId)).rejects.toMatchObject({
        name: 'DocumentFileRemovalError',
        httpStatus: 409,
        code: 'file_quoted_in_review',
        sessionIds: ['s-1', 's-2'],
      });
      await expect(removeDocumentFile(docId, fileId)).rejects.toMatchObject({
        name: 'DocumentFileRemovalError',
        httpStatus: 409,
        code: null,
        sessionIds: [],
      });
      await expect(removeDocumentFile(docId, fileId)).rejects.toMatchObject({
        name: 'DocumentFileRemovalError',
        httpStatus: 503,
        code: null,
        sessionIds: [],
      });
      await expect(removeDocumentFile(docId, fileId)).rejects.toMatchObject({
        name: 'DocumentFileRemovalError',
        httpStatus: 404,
        code: 'file_not_in_paper',
        sessionIds: [],
      });
      await expect(removeDocumentFile(docId, fileId)).rejects.toThrow(
        new AuthenticationError('Session expired - redirecting to login'),
      );
      await expect(removeDocumentFile(docId, fileId)).rejects.toThrow(
        DocumentFileRemovalContractError,
      );
      await expect(removeDocumentFile(docId, fileId)).rejects.toThrow(
        DocumentFileRemovalContractError,
      );
    });
  });

  describe('fetchDocumentList', () => {
    it('serializes the canonical query, propagates request options, and normalizes the response', async () => {
      const mockResponse = {
        documents: [{
          document_id: 'doc-1',
          user_id: 'user-1',
          filename: 'test-document.pdf',
          title: 'Test Document',
          status: 'COMPLETED',
          upload_timestamp: '2024-01-01T00:00:00Z',
          processing_started_at: null,
          processing_completed_at: null,
          file_size_bytes: 1024000,
          weaviate_tenant: 'tenant-user-1',
          chunk_count: 10,
          vector_count: 100,
          embedding_status: 'completed',
          error_message: null,
          source_provenance: null,
        }],
        total: 1,
        limit: 20,
        offset: 0,
      };

      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => mockResponse,
      });

      const controller = new AbortController();
      const result = await fetchDocumentList({
        page: 1,
        pageSize: 20,
        sortBy: 'filename',
        sortOrder: 'asc',
        search: 'test',
        embeddingStatus: ['completed', 'pending'],
        dateFrom: new Date('2026-08-01T00:00:00Z'),
        dateTo: new Date('2026-08-02T00:00:00Z'),
        minVectorCount: 0,
        maxVectorCount: 10,
      }, {
        signal: controller.signal,
        headers: { Accept: 'application/json' },
      });

      expect(result).toEqual({
        documents: [{
          id: 'doc-1',
          filename: 'test-document.pdf',
          title: 'Test Document',
          fileSize: 1024000,
          creationDate: '2024-01-01T00:00:00Z',
          processingStatus: 'completed',
          embeddingStatus: 'completed',
          errorMessage: null,
          chunkCount: 10,
          vectorCount: 100,
          sourceProvenance: null,
        }],
        total: 1,
        limit: 20,
        offset: 0,
      });
      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents?page=2&page_size=20&sort_by=filename&sort_order=asc&search=test&embedding_status=completed&embedding_status=pending&date_from=2026-08-01T00%3A00%3A00.000Z&date_to=2026-08-02T00%3A00%3A00.000Z&min_vector_count=0&max_vector_count=10',
        expect.objectContaining({
          credentials: 'include',
          signal: controller.signal,
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
          },
        })
      );
    });

    it('propagates shared API errors', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: false,
        status: 500,
        json: async () => ({ message: 'Server error' }),
      });

      await expect(fetchDocumentList({ page: 0, pageSize: 20 })).rejects.toThrow('Server error');
    });

    it('propagates request cancellation without logging an expected abort as an API error', async () => {
      const abortError = new DOMException('The operation was aborted', 'AbortError');
      const loggerError = vi.spyOn(logger, 'error');
      const controller = new AbortController();
      controller.abort();
      mockFetch.mockRejectedValueOnce(abortError);

      await expect(fetchDocumentList(
        { page: 0, pageSize: 20 },
        { signal: controller.signal },
      )).rejects.toBe(abortError);
      expect(loggerError).not.toHaveBeenCalled();

      loggerError.mockRestore();
    });
  });

  describe('normalizeDocumentListResponse', () => {
    it('preserves nullable canonical list fields without display fallbacks', () => {
      expect(normalizeDocumentListResponse({
        documents: [{
          document_id: 'doc-nullable',
          user_id: 'user-1',
          filename: 'nullable.pdf',
          title: null,
          status: 'PENDING',
          upload_timestamp: null,
          processing_started_at: null,
          processing_completed_at: null,
          file_size_bytes: null,
          weaviate_tenant: 'tenant-user-1',
          chunk_count: null,
          vector_count: null,
          embedding_status: 'pending',
          error_message: null,
          source_provenance: null,
        }],
        total: 1,
        limit: 20,
        offset: 0,
      }).documents[0]).toMatchObject({
        id: 'doc-nullable',
        filename: 'nullable.pdf',
        title: null,
        fileSize: null,
        creationDate: null,
        processingStatus: 'pending',
        chunkCount: null,
        vectorCount: null,
        sourceProvenance: null,
      });
    });

    it('preserves ready_file_count when returned on list items', () => {
      const normalized = normalizeDocumentListResponse({
        documents: [{
          document_id: 'doc-files',
          user_id: 'user-1',
          filename: 'with-supplements.pdf',
          title: 'With Supplements',
          status: 'COMPLETED',
          upload_timestamp: '2026-11-24T00:00:00Z',
          processing_started_at: null,
          processing_completed_at: null,
          file_size_bytes: 1024,
          weaviate_tenant: 'tenant-user-1',
          chunk_count: 12,
          vector_count: 12,
          ready_file_count: 3,
          embedding_status: 'completed',
          error_message: null,
          source_provenance: null,
        }],
        total: 1,
        limit: 20,
        offset: 0,
      });

      expect(normalized.documents[0]?.ready_file_count).toBe(3);
    });

    it('normalizes curator-managed reference_link summaries on list and detail responses', () => {
      const normalized = normalizeDocumentListResponse({
        documents: [{
          document_id: 'doc-linked',
          user_id: 'user-1',
          filename: 'linked.pdf',
          title: 'Linked Upload',
          status: 'COMPLETED',
          upload_timestamp: '2026-12-01T00:00:00Z',
          processing_started_at: null,
          processing_completed_at: null,
          file_size_bytes: 1024,
          weaviate_tenant: 'tenant-user-1',
          chunk_count: 10,
          vector_count: 10,
          embedding_status: 'completed',
          error_message: null,
          source_provenance: null,
          reference_link: {
            provider: 'abc_literature',
            reference_curie: 'AGRKB:101000000055784',
            reference_source: 'curator_link',
            reference_title: 'Canonical Paper Title',
            external_ids: { pmid: '23970418', doi: '10.1234/example' },
            linked_at: '2026-12-03T12:00:00Z',
            provider_supplement_count: 2,
          },
        }],
        total: 1,
        limit: 20,
        offset: 0,
      });

      expect(normalized.documents[0]?.referenceLink).toEqual({
        provider: 'abc_literature',
        referenceCurie: 'AGRKB:101000000055784',
        referenceSource: 'curator_link',
        referenceTitle: 'Canonical Paper Title',
        externalIds: { pmid: '23970418', doi: '10.1234/example' },
        linkedAt: '2026-12-03T12:00:00Z',
        providerSupplementCount: 2,
      });
    });
  });

  describe('library document reference API', () => {
    it('calls find, link, and unlink endpoints on /api/weaviate/documents/{id}/reference', async () => {
      mockFetch
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({
            status: 'found',
            message: 'Found.',
            reference_curie: 'AGRKB:101',
            reference_title: 'Paper Title',
            external_ids: { pmid: '12345' },
          }),
        })
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({
            status: 'linked',
            message: 'Linked.',
            reference_curie: 'AGRKB:101',
          }),
        })
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({
            status: 'unlinked',
            message: 'Unlinked.',
          }),
        });

      const found = await findLibraryDocumentReference('doc-1', 'PMID:12345');
      expect(found.status).toBe('found');
      expect(mockFetch).toHaveBeenNthCalledWith(
        1,
        '/api/weaviate/documents/doc-1/reference/find',
        expect.objectContaining({
          method: 'POST',
          body: JSON.stringify({ identifier: 'PMID:12345' }),
        }),
      );

      const linked = await linkLibraryDocumentReference('doc-1', 'PMID:12345');
      expect(linked.status).toBe('linked');
      expect(mockFetch).toHaveBeenNthCalledWith(
        2,
        '/api/weaviate/documents/doc-1/reference',
        expect.objectContaining({
          method: 'PUT',
          body: JSON.stringify({ identifier: 'PMID:12345' }),
        }),
      );

      const unlinked = await unlinkLibraryDocumentReference('doc-1');
      expect(unlinked.status).toBe('unlinked');
      expect(mockFetch).toHaveBeenNthCalledWith(
        3,
        '/api/weaviate/documents/doc-1/reference',
        expect.objectContaining({ method: 'DELETE' }),
      );
    });

    it('broadcasts document reference changes across tabs while ignoring same-tab echoes', () => {
      const channels = new Set<FakeBroadcastChannel>();
      class FakeBroadcastChannel {
        readonly name: string;
        private listeners = new Set<(event: MessageEvent<unknown>) => void>();

        constructor(name: string) {
          this.name = name;
          channels.add(this);
        }

        addEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
          if (type === 'message') {
            this.listeners.add(listener);
          }
        }

        removeEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
          if (type === 'message') {
            this.listeners.delete(listener);
          }
        }

        postMessage(data: unknown) {
          for (const target of channels) {
            if (target !== this && target.name === this.name) {
              for (const listener of target.listeners) {
                listener({ data } as MessageEvent<unknown>);
              }
            }
          }
        }

        close() {
          channels.delete(this);
        }
      }

      vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel);
      try {
        const listener = vi.fn();
        const unsubscribe = subscribeDocumentReferenceChanged(listener);

        // Same-tab broadcast must not echo back to listeners in the originating tab.
        broadcastDocumentReferenceChanged('doc-same-tab');
        expect(listener).not.toHaveBeenCalled();

        // Broadcast from another tab must be delivered to local subscribers.
        const remoteChannel = new FakeBroadcastChannel('ai-curation:document-reference');
        remoteChannel.postMessage({
          type: 'document-reference-changed',
          documentId: 'doc-remote-tab',
          senderId: 'other-tab-id',
        });
        expect(listener).toHaveBeenCalledTimes(1);
        expect(listener).toHaveBeenCalledWith('doc-remote-tab');

        remoteChannel.close();
        unsubscribe();
      } finally {
        vi.unstubAllGlobals();
      }
    });
  });

  describe('useDocument', () => {
    it('fetches and normalizes the authoritative flat document response', async () => {
      const mockRawResponse = {
        document_id: 'doc-1',
        job_id: 'job-1',
        user_id: 5,
        filename: 'mock.pdf',
        title: 'Mock paper',
        status: 'COMPLETED',
        upload_timestamp: '2024-01-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 10,
        error_message: null,
        source_provenance: {
          provider: 'abc_literature',
          provider_metadata: {
            display_label: 'ABC Literature',
            reference_label_priority: ['external_ids.pmid', 'reference_curie'],
          },
          reference_curie: 'AGRKB:101',
          external_ids: { pmid: '12345' },
          converted_artifact_id: 'converted-md-1',
          source_md5: 'abc123',
          access_group_ids: ['FB'],
          viewer_mode: 'local_pdf',
        },
      };

      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => mockRawResponse,
      });

      const { result } = renderHook(
        () => useDocument('doc-1'),
        { wrapper: createWrapper() }
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(result.current.data).toEqual({
        document: {
          id: 'doc-1',
          filename: 'mock.pdf',
          title: 'Mock paper',
          fileSize: 2048,
          creationDate: '2024-01-01T00:00:00Z',
          processingStatus: 'completed',
          errorMessage: null,
          chunkCount: 10,
          sourceProvenance: {
            provider: 'abc_literature',
            providerMetadata: {
              displayLabel: 'ABC Literature',
              referenceLabelPriority: ['external_ids.pmid', 'reference_curie'],
            },
            referenceId: null,
            referenceCurie: 'AGRKB:101',
            sourceFileId: null,
            pdfArtifactId: null,
            convertedArtifactId: 'converted-md-1',
            externalIds: { pmid: '12345' },
            sourceMd5: 'abc123',
            fileClass: null,
            fileExtension: null,
            artifactStatus: null,
            importStatus: null,
            importedAt: null,
            accessScope: null,
            accessGroupIds: ['FB'],
            viewerMode: 'local_pdf',
          },
        },
      });
      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/doc-1',
        expect.any(Object)
      );
    });

    it('does not fetch when ID is not provided', () => {
      const { result } = renderHook(
        () => useDocument(''),
        { wrapper: createWrapper() }
      );

      expect(mockFetch).not.toHaveBeenCalled();
      expect(result.current.fetchStatus).toBe('idle');
    });

  });

  describe('normalizeDocumentDetailResponse', () => {
    it('preserves explicit null provenance from the canonical response', () => {
      const normalized = normalizeDocumentDetailResponse({
        document_id: 'doc-null',
        job_id: null,
        user_id: 5,
        filename: 'null.pdf',
        title: null,
        status: 'PENDING',
        upload_timestamp: '2026-08-18T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 1,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: null,
        error_message: null,
        source_provenance: null,
      });

      expect(normalized.document.sourceProvenance).toBeNull();
    });

    it('preserves ready_file_count when returned on document details', () => {
      const normalized = normalizeDocumentDetailResponse({
        document_id: 'doc-files',
        job_id: null,
        user_id: 5,
        filename: 'files.pdf',
        title: null,
        status: 'COMPLETED',
        upload_timestamp: '2026-11-24T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 100,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 5,
        ready_file_count: 4,
        error_message: null,
        source_provenance: null,
      });

      expect(normalized.document.ready_file_count).toBe(4);
    });

    it('rejects the retired nested detail response shape', () => {
      expect(() => normalizeDocumentDetailResponse({
        document: { id: 'doc-retired', filename: 'retired.pdf' },
      } as never)).toThrow();
    });
  });

  describe('useDeleteDocument', () => {
    it('deletes a document and invalidates queries', async () => {
      const operationResult: OperationResult = {
        success: true,
        message: 'Document deleted successfully',
        document_id: 'doc-1',
        operation: 'delete_document',
        error: null,
      };
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => operationResult,
      });

      const { result } = renderHook(
        () => useDeleteDocument(),
        { wrapper: createWrapper() }
      );

      await expect(result.current.mutateAsync('doc-1')).resolves.toEqual(operationResult);

      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/doc-1',
        expect.objectContaining({ method: 'DELETE' })
      );
    });

    it('handles delete errors', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: false,
        json: async () => ({ detail: 'Cannot delete' }),
      });

      const { result } = renderHook(
        () => useDeleteDocument(),
        { wrapper: createWrapper() }
      );

      await expect(result.current.mutateAsync('doc-1')).rejects.toThrow('Cannot delete');
    });
  });

  describe('useReembedDocument', () => {
    it('returns the backend operation result when re-embedding a document', async () => {
      const operationResult: OperationResult = {
        success: true,
        message: 'Re-embedding initiated for 4 chunks',
        document_id: 'doc-1',
        operation: 'reembed_document',
        error: null,
      };

      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => operationResult,
      });

      const { result } = renderHook(
        () => useReembedDocument(),
        { wrapper: createWrapper() }
      );

      const response = await result.current.mutateAsync('doc-1');

      expect(response).toEqual(operationResult);
      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/doc-1/reembed',
        expect.objectContaining({ method: 'POST' })
      );
    });
  });

  describe('useWeaviateSettings', () => {
    it('fetches weaviate settings', async () => {
      const mockSettings = {
        embedding: {
          modelProvider: 'openai',
          modelName: 'text-embedding-3-small',
          dimensions: 1536,
          batchSize: 50,
        },
        database: {
          collectionName: 'Documents',
          schemaVersion: '1.0.0',
          replicationFactor: 1,
          consistency: 'eventual',
          vectorIndexType: 'hnsw',
        },
        availableModels: [],
      };

      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => mockSettings,
      });

      const { result } = renderHook(
        () => useWeaviateSettings(),
        { wrapper: createWrapper() }
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(result.current.data).toEqual(mockSettings);
    });
  });

  describe('useUpdateEmbeddingSettings', () => {
    it('updates embedding settings', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({}),
      });

      const { result } = renderHook(
        () => useUpdateEmbeddingSettings(),
        { wrapper: createWrapper() }
      );

      const config = {
        modelProvider: 'openai' as const,
        modelName: 'text-embedding-3-small',
        dimensions: 1536,
        batchSize: 50,
      };

      await result.current.mutateAsync(config);

      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/settings/embedding',
        expect.objectContaining({
          method: 'PUT',
          body: JSON.stringify(config),
        })
      );
    });
  });

  describe('useWeaviateHealth', () => {
    it('checks weaviate health status', async () => {
      const mockHealth = {
        status: 'healthy',
        message: 'All systems operational',
      };

      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => mockHealth,
      });

      const { result } = renderHook(
        () => useWeaviateHealth(),
        { wrapper: createWrapper() }
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(result.current.data).toEqual(mockHealth);
    });

    it('includes refetch interval', () => {
      const { result } = renderHook(
        () => useWeaviateHealth(),
        { wrapper: createWrapper() }
      );

      // Check that refetchInterval is set
      expect(result.current).toHaveProperty('refetch');
    });
  });

  describe('useDocumentChunks', () => {
    it('fetches document chunks with pagination', async () => {
      const mockChunks = {
        chunks: [],
        totalCount: 0,
      };

      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => mockChunks,
      });

      const { result } = renderHook(
        () => useDocumentChunks('doc-1', 1, 20),
        { wrapper: createWrapper() }
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/doc-1/chunks?page=1&pageSize=20',
        expect.any(Object)
      );
    });
  });

  describe('useUpdateChunkingStrategy', () => {
    it('updates chunking strategy', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({}),
      });

      const { result } = renderHook(
        () => useUpdateChunkingStrategy(),
        { wrapper: createWrapper() }
      );

      const strategy = {
        strategyName: 'research',
        chunkingMethod: 'by_title',
        maxCharacters: 1500,
        overlapCharacters: 200,
        includeMetadata: true,
        excludeElementTypes: ['Footer', 'Header'],
      };

      await result.current.mutateAsync(strategy);

      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/settings/chunking',
        expect.objectContaining({
          method: 'PUT',
          body: JSON.stringify(strategy),
        })
      );
    });
  });

  describe('manual supplement upload endpoints', () => {
    it('fetches and validates upload-options payload', async () => {
      const payload = {
        document_id: 'doc-123',
        can_upload: true,
        upload_disabled_reason: null,
        allowed_extensions: ['.pdf', '.xlsx', '.docx', '.csv', '.tsv', '.txt', '.md'],
        rejected_legacy_extensions: ['.xls', '.doc'],
        max_files_per_paper: 20,
        current_file_count: 2,
        remaining_file_slots: 18,
        max_pdf_bytes: 52_428_800,
        max_upload_bytes: 20_971_520,
        provider_upload: {
          supported: true,
          available: true,
          provider: 'abc_literature',
          provider_short_label: 'ABC',
          provider_display_label: 'Alliance Bibliography Central',
          reference_curie: 'AGRKB:101',
          reference_source: 'imported',
          eligible_groups: ['GROUP_A'],
          default_group: 'GROUP_A',
          default_checked: true,
          unavailable_reason: null,
        },
      };
      mockFetch.mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => payload,
      });

      const result = await fetchSupplementUploadOptions('doc-123');
      expect(result).toEqual(payload);
      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/doc-123/files/upload-options',
        expect.objectContaining({ credentials: 'include' }),
      );
    });

    it('rejects malformed upload-options payloads', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({ document_id: 'doc-123' }),
      });

      await expect(fetchSupplementUploadOptions('doc-123')).rejects.toThrow(
        'Supplement upload options response is missing required fields.',
      );
    });

    it('submits multipart FormData with save_to_provider and optional group_id and returns 201 ready response', async () => {
      const readyFile = {
        file_id: 'file-supp-1',
        role: 'supplement' as const,
        display_name: 'Table_S1.csv',
        display_mode: 'text' as const,
        status: 'ready' as const,
        tab_order: 1,
        page_count: null,
        content_url: null,
        download_url: '/api/weaviate/documents/doc-123/files/file-supp-1/download',
        text_url: '/api/pdf-viewer/documents/doc-123/files/file-supp-1/text',
      };
      const responsePayload = {
        status: 'ready' as const,
        document_id: 'doc-123',
        filename: 'Table_S1.csv',
        conversion_source: 'local_markdown' as const,
        saved_to_provider: true,
        provider: 'abc_literature',
        provider_file_id: 'abc-9',
        warnings: ['few_characters'],
        file: readyFile,
        job_id: null,
        job: null,
      };
      mockFetch.mockResolvedValueOnce(
        new Response(JSON.stringify(responsePayload), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        }),
      );

      const file = new File(['a,b\n1,2\n'], 'Table_S1.csv', { type: 'text/csv' });
      const result = await uploadDocumentSupplement('doc-123', {
        file,
        saveToProvider: true,
        groupId: 'GROUP_A',
      });

      expect(result).toEqual(responsePayload);
      const [url, init] = mockFetch.mock.calls[0] as [string, RequestInit];
      expect(url).toBe('/api/weaviate/documents/doc-123/files/upload');
      expect(init.method).toBe('POST');
      expect(init.credentials).toBe('include');
      const formData = init.body as FormData;
      expect((formData.get('file') as File).name).toBe('Table_S1.csv');
      expect(formData.get('save_to_provider')).toBe('true');
      expect(formData.get('group_id')).toBe('GROUP_A');
    });

    it('omits group_id when saveToProvider is false and requires valid job on 202 processing response', async () => {
      const processingJob = {
        job_id: 'job-99',
        document_id: 'doc-123',
        user_id: 7,
        filename: 'Supp.pdf',
        status: 'pending' as const,
        current_stage: 'adding_supplements',
        progress_percentage: 0,
        message: 'Queued Supp.pdf',
        cancel_requested: false,
        error_message: null,
        metadata: { job_kind: 'supplement_add' },
        created_at: '2026-12-04T18:00:00Z',
        updated_at: '2026-12-04T18:00:00Z',
        completed_at: null,
      };
      mockFetch.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            status: 'processing',
            document_id: 'doc-123',
            filename: 'Supp.pdf',
            conversion_source: 'local_pdfx',
            saved_to_provider: false,
            provider: null,
            provider_file_id: null,
            warnings: [],
            job_id: 'job-99',
            job: processingJob,
          }),
          { status: 202, headers: { 'Content-Type': 'application/json' } },
        ),
      );

      const file = new File(['%PDF-1.4'], 'Supp.pdf', { type: 'application/pdf' });
      const result = await uploadDocumentSupplement('doc-123', {
        file,
        saveToProvider: false,
        groupId: 'GROUP_A',
      });

      expect(result.status).toBe('processing');
      expect(result.document_id).toBe('doc-123');
      expect(result.filename).toBe('Supp.pdf');
      expect(result.job_id).toBe('job-99');
      expect(result.job).toEqual(processingJob);
      const [, init] = mockFetch.mock.calls[0] as [string, RequestInit];
      const formData = init.body as FormData;
      expect(formData.get('save_to_provider')).toBe('false');
      expect(formData.get('group_id')).toBeNull();
    });

    it('rejects malformed upload responses violating strict 201/202 contract', async () => {
      const file = new File(['a,b'], 'Table_S1.csv', { type: 'text/csv' });

      // Invalid conversion_source (no silent fallback)
      mockFetch.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            status: 'ready',
            conversion_source: 'unexpected_source',
            saved_to_provider: false,
            provider: null,
            provider_file_id: null,
            warnings: [],
            file: {
              file_id: 'f1',
              role: 'supplement',
              display_name: 'Table_S1.csv',
              display_mode: 'text',
              status: 'ready',
              tab_order: 1,
              page_count: null,
              content_url: null,
              download_url: '/api/weaviate/documents/doc-123/files/f1/download',
              text_url: '/api/pdf-viewer/documents/doc-123/files/f1/text',
            },
          }),
          { status: 201, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      await expect(
        uploadDocumentSupplement('doc-123', { file, saveToProvider: false }),
      ).rejects.toThrow('Supplement upload response has an invalid conversion_source.');

      // 201 ready missing required file payload
      mockFetch.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            status: 'ready',
            conversion_source: 'local_markdown',
            saved_to_provider: false,
            provider: null,
            provider_file_id: null,
            warnings: [],
            file: null,
          }),
          { status: 201, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      await expect(
        uploadDocumentSupplement('doc-123', { file, saveToProvider: false }),
      ).rejects.toThrow('Ready supplement upload response is missing its required file payload.');

      // 202 processing missing required job payload
      mockFetch.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            status: 'processing',
            conversion_source: 'local_pdfx',
            saved_to_provider: false,
            provider: null,
            provider_file_id: null,
            warnings: [],
            job_id: 'job-missing-obj',
            job: null,
          }),
          { status: 202, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      await expect(
        uploadDocumentSupplement('doc-123', { file, saveToProvider: false }),
      ).rejects.toThrow('Processing supplement upload response is missing its required job payload.');

      // status: 'ready' with HTTP 200 instead of 201
      mockFetch.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            status: 'ready',
            conversion_source: 'local_markdown',
            saved_to_provider: false,
            provider: null,
            provider_file_id: null,
            warnings: [],
            file: {
              file_id: 'f1',
              role: 'supplement',
              display_name: 'Table_S1.csv',
              display_mode: 'text',
              status: 'ready',
              tab_order: 1,
              page_count: null,
              content_url: null,
              download_url: '/api/weaviate/documents/doc-123/files/f1/download',
              text_url: '/api/pdf-viewer/documents/doc-123/files/f1/text',
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      await expect(
        uploadDocumentSupplement('doc-123', { file, saveToProvider: false }),
      ).rejects.toThrow('Ready supplement upload response must return HTTP 201 (got 200).');

      // status: 'processing' with HTTP 201 instead of 202
      mockFetch.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            status: 'processing',
            conversion_source: 'local_pdfx',
            saved_to_provider: false,
            provider: null,
            provider_file_id: null,
            warnings: [],
            job_id: 'job-wrong-status',
            job: {
              job_id: 'job-wrong-status',
              document_id: 'doc-123',
              user_id: 7,
              filename: 'Supp.pdf',
              status: 'pending',
              progress_percentage: 0,
              cancel_requested: false,
              created_at: '2026-12-04T18:00:00Z',
              updated_at: '2026-12-04T18:00:00Z',
            },
          }),
          { status: 201, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      await expect(
        uploadDocumentSupplement('doc-123', { file, saveToProvider: false }),
      ).rejects.toThrow('Processing supplement upload response must return HTTP 202 (got 201).');

      // status: 'processing' with job.document_id belonging to another document
      mockFetch.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            status: 'processing',
            conversion_source: 'local_pdfx',
            saved_to_provider: false,
            provider: null,
            provider_file_id: null,
            warnings: [],
            job_id: 'job-other-doc',
            job: {
              job_id: 'job-other-doc',
              document_id: 'doc-other',
              user_id: 7,
              filename: 'Supp.pdf',
              status: 'pending',
              progress_percentage: 0,
              cancel_requested: false,
              created_at: '2026-12-04T18:00:00Z',
              updated_at: '2026-12-04T18:00:00Z',
            },
          }),
          { status: 202, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      await expect(
        uploadDocumentSupplement('doc-123', { file, saveToProvider: false }),
      ).rejects.toThrow('Processing supplement upload response job belongs to a different document.');
    });

    it('throws UploadDocumentSupplementError preserving can_retry_local_only on ABC 422 and does not redirect on structured 401', async () => {
      mockFetch.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: {
              error: 'provider_upload_rejected',
              code: 'provider_upload_rejected',
              message: 'Paper is not in MOD corpus.',
              can_retry_local_only: true,
              provider: 'abc_literature',
              provider_status_code: 422,
            },
          }),
          { status: 422, headers: { 'Content-Type': 'application/json' } },
        ),
      );

      const file = new File(['a,b'], 'Table_S1.csv', { type: 'text/csv' });
      await expect(
        uploadDocumentSupplement('doc-123', { file, saveToProvider: true, groupId: 'GROUP_A' }),
      ).rejects.toMatchObject({
        name: 'UploadDocumentSupplementError',
        httpStatus: 422,
        code: 'provider_upload_rejected',
        message: 'Paper is not in MOD corpus.',
        canRetryLocalOnly: true,
        provider: 'abc_literature',
        providerStatusCode: 422,
      });

      // Structured 401 (expired provider token) surfaces UploadDocumentSupplementError cleanly
      // instead of redirecting away from the dialog.
      mockFetch.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: {
              error: 'login_expired',
              code: 'login_expired',
              message: 'Sign in again for ABC.',
              can_retry_local_only: true,
            },
          }),
          { status: 401, headers: { 'Content-Type': 'application/json' } },
        ),
      );

      await expect(
        uploadDocumentSupplement('doc-123', { file, saveToProvider: true, groupId: 'GROUP_A' }),
      ).rejects.toBeInstanceOf(UploadDocumentSupplementError);
    });
  });

  describe('lookupDocumentByReference and import_batch_limit', () => {
    it('parses import_batch_limit from source-provider configuration when provided', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          provider: 'abc_literature',
          import_enabled: true,
          import_batch_limit: 12,
          presentation: { display_label: 'ABC Literature' },
        }),
      });

      await expect(fetchDocumentSourceProviderConfiguration()).resolves.toEqual({
        provider: 'abc_literature',
        importEnabled: true,
        importBatchLimit: 12,
        presentation: {
          displayLabel: 'ABC Literature',
          referenceLabelPriority: null,
        },
      });
    });

    it('fetches DB-first reference lookup via lookupDocumentByReference', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          found: true,
          reference: 'AGRKB:101000001310396',
          normalized_reference: 'AGRKB:101000001310396',
          document_id: 'doc-123',
          filename: 'paper.pdf',
          title: 'Paper Title',
          status: 'completed',
        }),
      });

      await expect(lookupDocumentByReference('AGRKB:101000001310396')).resolves.toEqual({
        found: true,
        reference: 'AGRKB:101000001310396',
        normalizedReference: 'AGRKB:101000001310396',
        documentId: 'doc-123',
        filename: 'paper.pdf',
        title: 'Paper Title',
        status: 'completed',
      });
      expect(mockFetch).toHaveBeenCalledWith(
        '/api/weaviate/documents/lookup-by-reference?reference=AGRKB%3A101000001310396',
        expect.objectContaining({ credentials: 'include' }),
      );
    });

    it('parses an explicit library miss via lookupDocumentByReference', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          found: false,
          reference: 'PMID:12345678',
          normalized_reference: 'PMID:12345678',
          document_id: null,
          filename: null,
          title: null,
          status: null,
        }),
      });

      await expect(lookupDocumentByReference('PMID:12345678')).resolves.toEqual({
        found: false,
        reference: 'PMID:12345678',
        normalizedReference: 'PMID:12345678',
        documentId: null,
        filename: null,
        title: null,
        status: null,
      });
    });

    it.each([
      ['missing found', { reference: 'AGRKB:101000001310396' }],
      ['string found', { found: 'true', reference: 'AGRKB:101000001310396' }],
      ['numeric found', { found: 1, reference: 'AGRKB:101000001310396' }],
      ['null found', { found: null, reference: 'AGRKB:101000001310396' }],
      ['missing reference', { found: false }],
      ['empty reference', { found: false, reference: '' }],
      ['whitespace reference', { found: false, reference: '   ' }],
      ['non-string reference', { found: true, reference: 12345, document_id: 'doc-123' }],
      ['null payload', null],
    ])(
      'rejects malformed lookupDocumentByReference payload (%s) instead of returning a miss',
      async (_label, payload) => {
        mockFetch.mockResolvedValueOnce({
          ok: true,
          json: async () => payload,
        });

        await expect(lookupDocumentByReference('AGRKB:101000001310396')).rejects.toThrow(
          /invalid response/i,
        );
      },
    );
  });

});
