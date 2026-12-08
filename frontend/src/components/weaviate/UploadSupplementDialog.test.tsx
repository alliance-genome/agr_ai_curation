import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type {
  SupplementUploadOptionsResponse,
  SupplementUploadResponse,
} from '@/services/weaviate';

import UploadSupplementDialog, {
  formatUploadSizeLimit,
  formatUploadWarning,
} from './UploadSupplementDialog';

const DOCUMENT_ID = '11111111-1111-1111-1111-111111111111';
const UPLOAD_OPTIONS_URL = `/api/weaviate/documents/${DOCUMENT_ID}/files/upload-options`;
const UPLOAD_URL = `/api/weaviate/documents/${DOCUMENT_ID}/files/upload`;

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function makeReadyViewerFile(displayName: string, fileId = '55555555-5555-5555-5555-555555555555') {
  return {
    file_id: fileId,
    role: 'supplement' as const,
    display_name: displayName,
    display_mode: 'text' as const,
    status: 'ready' as const,
    tab_order: 1,
    page_count: null,
    content_url: null,
    download_url: `/api/weaviate/documents/${DOCUMENT_ID}/files/${fileId}/download`,
    text_url: `/api/pdf-viewer/documents/${DOCUMENT_ID}/files/${fileId}/text`,
  };
}

function makeUploadOptions(
  overrides: Partial<SupplementUploadOptionsResponse> = {},
): SupplementUploadOptionsResponse {
  return {
    document_id: DOCUMENT_ID,
    can_upload: true,
    upload_disabled_reason: null,
    allowed_extensions: ['.pdf', '.xlsx', '.docx', '.csv', '.tsv', '.txt', '.md'],
    rejected_legacy_extensions: ['.xls', '.doc'],
    max_files_per_paper: 20,
    current_file_count: 1,
    remaining_file_slots: 19,
    max_pdf_bytes: 52_428_800,
    max_upload_bytes: 20_971_520,
    provider_upload: {
      supported: true,
      available: true,
      provider: 'abc_literature',
      provider_short_label: 'ABC',
      provider_display_label: 'Alliance Bibliography Central',
      reference_curie: 'AGRKB:101000000123',
      reference_source: 'imported',
      eligible_groups: ['GROUP_A'],
      default_group: 'GROUP_A',
      default_checked: true,
      unavailable_reason: null,
    },
    ...overrides,
  };
}

function renderDialog(
  props: Partial<React.ComponentProps<typeof UploadSupplementDialog>> = {},
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  const onClose = props.onClose ?? vi.fn();
  const onUploaded = props.onUploaded ?? vi.fn();
  const view = render(
    <QueryClientProvider client={client}>
      <UploadSupplementDialog
        open={props.open ?? true}
        documentId={props.documentId ?? DOCUMENT_ID}
        documentTitle={props.documentTitle ?? 'Study of daf-16'}
        onClose={onClose}
        onUploaded={onUploaded}
      />
    </QueryClientProvider>,
  );
  return { ...view, onClose, onUploaded, client };
}

function chooseFile(file: File) {
  const input = screen.getByLabelText('Choose supplemental file') as HTMLInputElement;
  // Use fireEvent.change so non-accept extensions (.xls, .doc, .zip) can also be tested
  // just as users can pick "All files" or drag-and-drop them in a real browser.
  fireEvent.change(input, { target: { files: [file] } });
}

describe('UploadSupplementDialog', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('formats binary MiB and decimal SI size limits and upload warnings cleanly', () => {
    expect(formatUploadSizeLimit(52_428_800)).toBe('50 MB');
    expect(formatUploadSizeLimit(20_971_520)).toBe('20 MB');
    expect(formatUploadSizeLimit(20_000_000)).toBe('20 MB');
    expect(formatUploadSizeLimit(1_500_000)).toBe('1.5 MB');
    expect(formatUploadWarning('few_characters')).toBe('This file has very little extractable text.');
    expect(formatUploadWarning('few_characters:84')).toBe('Little text: about 84 characters');
    expect(formatUploadWarning('Custom note')).toBe('Custom note');
  });

  it('shows loading state, recovers from upload-options failure via Try again, and initializes single-MOD default_checked checkbox', async () => {
    let optionsCalls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === UPLOAD_OPTIONS_URL) {
        optionsCalls += 1;
        if (optionsCalls === 1) {
          return jsonResponse({ detail: 'temporary outage' }, 503);
        }
        return jsonResponse(makeUploadOptions());
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    renderDialog();

    expect(await screen.findByText('Could not load upload options for this paper.')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }));

    const checkbox = await screen.findByRole('checkbox', { name: 'Also save to ABC (GROUP_A)' });
    expect(checkbox).toBeChecked();
    expect(
      screen.getByText(/Supported formats: \.pdf, \.xlsx, \.docx, \.csv, \.tsv, \.txt, \.md/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Up to 20 MB \(PDFs up to 50 MB\) • 19 file slots remaining/)).toBeInTheDocument();
    expect(
      screen.getByText(
        'Uploads the supplement to ABC for your group and triggers conversion; uncheck to store only in AI Curation.',
      ),
    ).toBeInTheDocument();
  });

  it('uses provider-neutral labels from upload-options without hardcoding ABC', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          makeUploadOptions({
            provider_upload: {
              supported: true,
              available: true,
              provider: 'genome_archive',
              provider_short_label: 'GA',
              provider_display_label: 'Genome Archive',
              reference_curie: 'GA:42',
              reference_source: 'imported',
              eligible_groups: ['GROUP_C'],
              default_group: 'GROUP_C',
              default_checked: true,
              unavailable_reason: null,
            },
          }),
        ),
      ),
    );

    renderDialog();

    const checkbox = await screen.findByRole('checkbox', { name: 'Also save to GA (GROUP_C)' });
    expect(checkbox).toBeChecked();
    expect(screen.queryByText(/ABC/)).not.toBeInTheDocument();
  });

  it.each([
    {
      reason: 'paper_not_completed',
      expected: 'Files can be uploaded once this paper has finished processing.',
    },
    {
      reason: 'import_in_progress',
      expected: "This paper's import is still running. You can add or remove files when it has finished.",
    },
    {
      reason: 'paper_file_limit',
      expected: 'Too many files for one paper: at most 20, including the main paper.',
    },
  ])('renders disabled banner and disables inputs when can_upload is false ($reason)', async ({ reason, expected }) => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          makeUploadOptions({
            can_upload: false,
            upload_disabled_reason: reason,
            remaining_file_slots: reason === 'paper_file_limit' ? 0 : 19,
          }),
        ),
      ),
    );

    renderDialog();

    expect(await screen.findByText(expected)).toBeInTheDocument();
    expect(screen.getByLabelText('Choose supplemental file')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Upload' })).toBeDisabled();
  });

  it('requires group selection for multi-MOD curators when Also save to ABC is checked and sends selected group_id', async () => {
    const capturedFormEntries: Array<Record<string, unknown>> = [];
    const readyResponse: SupplementUploadResponse = {
      status: 'ready',
      conversion_source: 'local_markdown',
      saved_to_provider: true,
      provider: 'abc_literature',
      provider_file_id: 'abc-file-9',
      warnings: [],
      file: makeReadyViewerFile('Table_S1.csv'),
    };

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === UPLOAD_OPTIONS_URL) {
          return jsonResponse(
            makeUploadOptions({
              provider_upload: {
                supported: true,
                available: true,
                provider: 'abc_literature',
                provider_short_label: 'ABC',
                provider_display_label: 'Alliance Bibliography Central',
                reference_curie: 'AGRKB:101',
                reference_source: 'linked',
                eligible_groups: ['GROUP_B', 'GROUP_A'],
                default_group: null,
                default_checked: false,
                unavailable_reason: null,
              },
            }),
          );
        }
        if (url === UPLOAD_URL && init?.method === 'POST') {
          const formData = init.body as FormData;
          capturedFormEntries.push({
            file: (formData.get('file') as File | null)?.name,
            save_to_provider: formData.get('save_to_provider'),
            group_id: formData.get('group_id'),
          });
          return jsonResponse(readyResponse, 201);
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const { onUploaded } = renderDialog();

    const checkbox = await screen.findByRole('checkbox', { name: 'Also save to ABC' });
    expect(checkbox).not.toBeChecked();

    chooseFile(new File(['col1,col2\n1,2\n'], 'Table_S1.csv', { type: 'text/csv' }));
    expect(screen.getByRole('button', { name: 'Upload' })).toBeEnabled();

    // Check "Also save to ABC" -> must require group choice before enabling Upload.
    await userEvent.click(checkbox);
    expect(screen.getByRole('combobox', { name: 'Group' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Upload' })).toBeDisabled();

    await userEvent.click(screen.getByRole('combobox', { name: 'Group' }));
    await userEvent.click(await screen.findByRole('option', { name: 'GROUP_B' }));

    const uploadButton = screen.getByRole('button', { name: 'Upload' });
    expect(uploadButton).toBeEnabled();
    await userEvent.click(uploadButton);

    expect(await screen.findByText(/"Table_S1\.csv" was added to this paper\. Also saved to ABC\./)).toBeInTheDocument();
    expect(capturedFormEntries).toEqual([
      {
        file: 'Table_S1.csv',
        save_to_provider: 'true',
        group_id: 'GROUP_B',
      },
    ]);
    expect(onUploaded).toHaveBeenCalledWith(expect.objectContaining(readyResponse), 'Table_S1.csv');
  });

  it('shows muted local-only note on unlinked papers without blocking local upload', async () => {
    let sentSaveToProvider: FormDataEntryValue | null = null;
    let sentGroupId: FormDataEntryValue | null = 'unset';

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === UPLOAD_OPTIONS_URL) {
          return jsonResponse(
            makeUploadOptions({
              provider_upload: {
                supported: true,
                available: false,
                provider: 'abc_literature',
                provider_short_label: 'ABC',
                provider_display_label: 'Alliance Bibliography Central',
                reference_curie: null,
                reference_source: null,
                eligible_groups: [],
                default_group: null,
                default_checked: false,
                unavailable_reason: 'no_reference_link',
              },
            }),
          );
        }
        if (url === UPLOAD_URL && init?.method === 'POST') {
          const formData = init.body as FormData;
          sentSaveToProvider = formData.get('save_to_provider');
          sentGroupId = formData.get('group_id');
          return jsonResponse(
            {
              status: 'ready',
              conversion_source: 'local_markdown',
              saved_to_provider: false,
              provider: null,
              provider_file_id: null,
              warnings: ['few_characters:42'],
              file: makeReadyViewerFile('notes.md'),
            },
            201,
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    renderDialog();

    expect(
      await screen.findByText(
        'Will be stored locally in AI Curation. Link this paper to an ABC reference to also save supplements to ABC.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();

    chooseFile(new File(['# Notes\nshort'], 'notes.md', { type: 'text/markdown' }));
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));

    expect(await screen.findByText('"notes.md" was added to this paper.')).toBeInTheDocument();
    expect(screen.getByText('Little text: about 42 characters')).toBeInTheDocument();
    expect(sentSaveToProvider).toBe('false');
    expect(sentGroupId).toBeNull();
  });

  it('gives immediate friendly client-side refusal for legacy .xls/.doc, unsupported types, and oversized files', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          makeUploadOptions({
            max_upload_bytes: 1024,
            max_pdf_bytes: 2048,
          }),
        ),
      ),
    );

    renderDialog();
    await screen.findByRole('checkbox', { name: 'Also save to ABC (GROUP_A)' });

    // Legacy .xls
    chooseFile(new File(['legacy'], 'Table_S1.xls', { type: 'application/vnd.ms-excel' }));
    expect(
      screen.getByText(
        'Legacy .xls/.doc formats are not supported. Please convert to .xlsx, .docx, or .pdf and try again.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Upload' })).toBeDisabled();

    // Legacy .doc via drag-and-drop
    const dropzone = screen.getByTestId('supplement-upload-dropzone');
    fireEvent.drop(dropzone, {
      dataTransfer: {
        files: [new File(['legacy'], 'Methods.doc', { type: 'application/msword' })],
      },
    });
    expect(
      screen.getByText(
        'Legacy .xls/.doc formats are not supported. Please convert to .xlsx, .docx, or .pdf and try again.',
      ),
    ).toBeInTheDocument();

    // Unsupported extension
    chooseFile(new File(['archive'], 'bundle.zip', { type: 'application/zip' }));
    expect(screen.getByText(/"bundle\.zip" is not a supported file type\./)).toBeInTheDocument();

    // Oversized non-PDF (against backend max_upload_bytes = 1024)
    chooseFile(new File([new Uint8Array(1500)], 'big.csv', { type: 'text/csv' }));
    expect(screen.getByText('"big.csv" exceeds the 1 KB upload size limit.')).toBeInTheDocument();

    // Oversized PDF (against backend max_pdf_bytes = 2048)
    chooseFile(new File([new Uint8Array(2500)], 'big.pdf', { type: 'application/pdf' }));
    expect(screen.getByText('"big.pdf" exceeds the 2 KB PDF size limit.')).toBeInTheDocument();

    // Valid PDF within max_pdf_bytes = 2048 (even though > max_upload_bytes = 1024)
    chooseFile(new File([new Uint8Array(1500)], 'ok.pdf', { type: 'application/pdf' }));
    expect(screen.getByTestId('selected-supplement-file')).toHaveTextContent('ok.pdf');
    expect(screen.getByRole('button', { name: 'Upload' })).toBeEnabled();
  });

  it('preserves file on ABC 422 (can_retry_local_only: true) and supports both Retry with ABC and Upload locally only', async () => {
    const submissions: Array<{ file: string | null; saveToProvider: string | null; groupId: string | null }> = [];
    let attempt = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === UPLOAD_OPTIONS_URL) {
          return jsonResponse(makeUploadOptions());
        }
        if (url === UPLOAD_URL && init?.method === 'POST') {
          attempt += 1;
          const formData = init.body as FormData;
          submissions.push({
            file: (formData.get('file') as File | null)?.name ?? null,
            saveToProvider: (formData.get('save_to_provider') as string | null) ?? null,
            groupId: (formData.get('group_id') as string | null) ?? null,
          });
          if (attempt <= 2) {
            return jsonResponse(
              {
                detail: {
                  error: 'provider_upload_rejected',
                  code: 'provider_upload_rejected',
                  message: 'ABC rejected the file because this paper is not in the GROUP_A corpus.',
                  can_retry_local_only: true,
                  provider: 'abc_literature',
                  provider_status_code: 422,
                },
              },
              422,
            );
          }
          return jsonResponse(
            {
              status: 'ready',
              conversion_source: 'local_markdown',
              saved_to_provider: false,
              provider: null,
              provider_file_id: null,
              warnings: [],
              file: makeReadyViewerFile('Table_S2.tsv'),
            },
            201,
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const { onUploaded } = renderDialog();
    await screen.findByRole('checkbox', { name: 'Also save to ABC (GROUP_A)' });

    chooseFile(new File(['gene\tscore\ndaf-16\t1\n'], 'Table_S2.tsv', { type: 'text/tab-separated-values' }));
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));

    // 422 error keeps file intact and offers BOTH actions.
    expect(
      await screen.findByText('ABC rejected the file because this paper is not in the GROUP_A corpus.'),
    ).toBeInTheDocument();
    expect(screen.getByTestId('selected-supplement-file')).toHaveTextContent('Table_S2.tsv');

    // First try "Retry with ABC" -> re-submits with save_to_provider='true' & group_id='GROUP_A'.
    await userEvent.click(screen.getByRole('button', { name: 'Retry with ABC' }));
    await waitFor(() => expect(submissions).toHaveLength(2));
    expect(submissions[1]).toEqual({
      file: 'Table_S2.tsv',
      saveToProvider: 'true',
      groupId: 'GROUP_A',
    });

    // Now click "Upload locally only" -> re-submits the exact same file with save_to_provider='false' & no group_id.
    await userEvent.click(screen.getByRole('button', { name: 'Upload locally only' }));
    expect(await screen.findByText('"Table_S2.tsv" was added to this paper.')).toBeInTheDocument();
    expect(submissions[2]).toEqual({
      file: 'Table_S2.tsv',
      saveToProvider: 'false',
      groupId: null,
    });
    expect(onUploaded).toHaveBeenCalledTimes(1);
  });

  it('handles 401 login_expired without losing the selected file and allows unchecking to upload locally', async () => {
    const submissions: Array<string | null> = [];
    let attempt = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === UPLOAD_OPTIONS_URL) {
          return jsonResponse(makeUploadOptions());
        }
        if (url === UPLOAD_URL && init?.method === 'POST') {
          attempt += 1;
          const formData = init.body as FormData;
          submissions.push(formData.get('save_to_provider') as string | null);
          if (attempt === 1) {
            return jsonResponse(
              {
                detail: {
                  error: 'login_expired',
                  code: 'login_expired',
                  message: 'Your ABC sign-in expired. Sign in again to save to ABC.',
                  can_retry_local_only: false,
                },
              },
              401,
            );
          }
          return jsonResponse(
            {
              status: 'ready',
              conversion_source: 'local_markdown',
              saved_to_provider: false,
              provider: null,
              provider_file_id: null,
              warnings: [],
              file: makeReadyViewerFile('Table_S2.tsv'),
            },
            201,
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    renderDialog();
    const checkbox = await screen.findByRole('checkbox', { name: 'Also save to ABC (GROUP_A)' });
    chooseFile(new File(['hello'], 'readme.txt', { type: 'text/plain' }));
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));

    expect(
      await screen.findByText('Your ABC sign-in expired. Sign in again to save to ABC.'),
    ).toBeInTheDocument();
    expect(screen.getByText(/uncheck "Also save to ABC" to upload locally/i)).toBeInTheDocument();
    expect(screen.getByTestId('selected-supplement-file')).toHaveTextContent('readme.txt');

    await userEvent.click(checkbox);
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));
    expect(await screen.findByText('"readme.txt" was added to this paper.')).toBeInTheDocument();
    expect(submissions).toEqual(['true', 'false']);
  });

  it('locks controls while upload is in flight and shows background processing notice on 202 Accepted', async () => {
    let resolveUpload!: (response: Response) => void;
    const uploadPromise = new Promise<Response>((resolve) => {
      resolveUpload = resolve;
    });

    const acceptedResponse: SupplementUploadResponse = {
      status: 'processing',
      conversion_source: 'local_pdfx',
      saved_to_provider: true,
      provider: 'abc_literature',
      provider_file_id: 'abc-pdf-77',
      warnings: [],
      job_id: 'job-sup-77',
      job: {
        job_id: 'job-sup-77',
        document_id: DOCUMENT_ID,
        user_id: 7,
        filename: 'Supplement_S1.pdf',
        status: 'pending',
        current_stage: 'adding_supplements',
        progress_percentage: 0,
        message: 'Processing Supplement_S1.pdf',
        cancel_requested: false,
        error_message: null,
        metadata: { job_kind: 'supplement_add' },
        created_at: '2026-12-04T18:00:00Z',
        updated_at: '2026-12-04T18:00:00Z',
        completed_at: null,
      },
    };

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === UPLOAD_OPTIONS_URL) {
          return jsonResponse(makeUploadOptions());
        }
        if (url === UPLOAD_URL && init?.method === 'POST') {
          return await uploadPromise;
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const { onClose, onUploaded } = renderDialog();
    await screen.findByRole('checkbox', { name: 'Also save to ABC (GROUP_A)' });

    chooseFile(new File(['%PDF-1.4'], 'Supplement_S1.pdf', { type: 'application/pdf' }));
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));

    expect(screen.getByRole('button', { name: 'Uploading...' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled();
    expect(screen.getByLabelText('Close upload supplemental file dialog')).toBeDisabled();

    resolveUpload(jsonResponse(acceptedResponse, 202));

    expect(
      await screen.findByText(
        /"Supplement_S1\.pdf" was accepted and is processing in the background\. You can follow progress in Files and PDF Jobs\. Also saved to ABC\./,
      ),
    ).toBeInTheDocument();
    expect(onUploaded).toHaveBeenCalledWith(
      expect.objectContaining(acceptedResponse),
      'Supplement_S1.pdf',
    );
    expect(screen.queryByRole('button', { name: 'Upload' })).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('clears native input value on selection and rejects dropped folders and multi-file drops', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse(makeUploadOptions())),
    );

    renderDialog();
    await screen.findByRole('checkbox', { name: 'Also save to ABC (GROUP_A)' });

    const input = screen.getByLabelText('Choose supplemental file') as HTMLInputElement;
    const dropzone = screen.getByTestId('supplement-upload-dropzone');

    // Choose A via picker -> native input.value is cleared immediately so A can be picked again later.
    const fileA = new File(['a,b\n1,2\n'], 'File_A.csv', { type: 'text/csv' });
    fireEvent.change(input, { target: { files: [fileA] } });
    expect(input.value).toBe('');
    expect(screen.getByTestId('selected-supplement-file')).toHaveTextContent('File_A.csv');

    // Drop B -> replaces selection with B.
    const fileB = new File(['x,y\n3,4\n'], 'File_B.csv', { type: 'text/csv' });
    fireEvent.drop(dropzone, { dataTransfer: { files: [fileB], items: [] } });
    expect(screen.getByTestId('selected-supplement-file')).toHaveTextContent('File_B.csv');

    // Choose A again -> updates cleanly back to A.
    fireEvent.change(input, { target: { files: [fileA] } });
    expect(screen.getByTestId('selected-supplement-file')).toHaveTextContent('File_A.csv');

    // Drop a folder -> clears selected file and shows folder refusal.
    fireEvent.drop(dropzone, {
      dataTransfer: {
        files: [new File([], 'my-folder')],
        items: [{ webkitGetAsEntry: () => ({ isDirectory: true }) }],
      },
    });
    expect(
      screen.getByText('Folders cannot be uploaded. Please drop a single supported file.'),
    ).toBeInTheDocument();
    expect(screen.queryByTestId('selected-supplement-file')).not.toBeInTheDocument();

    // Select a valid file again, then drop multiple files -> clears selection and shows single-file refusal.
    fireEvent.change(input, { target: { files: [fileA] } });
    expect(screen.getByTestId('selected-supplement-file')).toHaveTextContent('File_A.csv');
    fireEvent.drop(dropzone, {
      dataTransfer: {
        files: [fileA, fileB],
        items: [],
      },
    });
    expect(screen.getByText('Please drop one file at a time.')).toBeInTheDocument();
    expect(screen.queryByTestId('selected-supplement-file')).not.toBeInTheDocument();
  });

  it('persists server-returned eligibleGroups across error clearing on unauthorized_group / multiple_active_groups recovery', async () => {
    const submissions: Array<{ saveToProvider: string | null; groupId: string | null }> = [];
    let attempt = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === UPLOAD_OPTIONS_URL) {
          return jsonResponse(makeUploadOptions());
        }
        if (url === UPLOAD_URL && init?.method === 'POST') {
          attempt += 1;
          const formData = init.body as FormData;
          submissions.push({
            saveToProvider: (formData.get('save_to_provider') as string | null) ?? null,
            groupId: (formData.get('group_id') as string | null) ?? null,
          });
          if (attempt === 1) {
            return jsonResponse(
              {
                detail: {
                  error: 'unauthorized_group',
                  code: 'unauthorized_group',
                  message: 'Your GROUP_A group is not authorized here; choose another eligible group.',
                  can_retry_local_only: false,
                  eligible_groups: ['GROUP_B', 'GROUP_C'],
                },
              },
              403,
            );
          }
          return jsonResponse(
            {
              status: 'ready',
              conversion_source: 'local_markdown',
              saved_to_provider: true,
              provider: 'abc_literature',
              provider_file_id: 'abc-zfin-1',
              warnings: [],
              file: makeReadyViewerFile('Table_S3.csv'),
            },
            201,
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    renderDialog();
    await screen.findByRole('checkbox', { name: 'Also save to ABC (GROUP_A)' });
    chooseFile(new File(['a,b\n1,2\n'], 'Table_S3.csv', { type: 'text/csv' }));
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));

    // Server returned updated eligible_groups ['GROUP_B', 'GROUP_C']: Select appears, selectedGroup resets to ''.
    expect(
      await screen.findByText('Your GROUP_A group is not authorized here; choose another eligible group.'),
    ).toBeInTheDocument();
    const groupSelect = screen.getByRole('combobox', { name: 'Group' });
    expect(screen.getByRole('button', { name: 'Upload' })).toBeDisabled();

    // Choosing 'GROUP_C' clears uploadError WITHOUT causing the Group Select to vanish.
    await userEvent.click(groupSelect);
    await userEvent.click(await screen.findByRole('option', { name: 'GROUP_C' }));
    expect(screen.getByRole('combobox', { name: 'Group' })).toHaveTextContent('GROUP_C');
    expect(screen.queryByText(/not authorized/)).not.toBeInTheDocument();

    // Submitting sends the newly selected group_id 'GROUP_C'.
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));
    expect(
      await screen.findByText(/"Table_S3\.csv" was added to this paper\. Also saved to ABC\./),
    ).toBeInTheDocument();
    expect(submissions).toEqual([
      { saveToProvider: 'true', groupId: 'GROUP_A' },
      { saveToProvider: 'true', groupId: 'GROUP_C' },
    ]);
  });

  it('suppresses the redundant import_in_progress disabled banner after 202 Accepted when upload-options refetches', async () => {
    let optionsCalls = 0;
    const acceptedResponse: SupplementUploadResponse = {
      status: 'processing',
      conversion_source: 'local_pdfx',
      saved_to_provider: false,
      provider: null,
      provider_file_id: null,
      warnings: [],
      job_id: 'job-202-banner',
      job: {
        job_id: 'job-202-banner',
        document_id: DOCUMENT_ID,
        user_id: 7,
        filename: 'Supp.pdf',
        status: 'running',
        current_stage: 'adding_supplements',
        progress_percentage: 10,
        message: 'Processing Supp.pdf',
        cancel_requested: false,
        error_message: null,
        metadata: { job_kind: 'supplement_add' },
        created_at: '2026-12-04T18:00:00Z',
        updated_at: '2026-12-04T18:00:00Z',
        completed_at: null,
      },
    };

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === UPLOAD_OPTIONS_URL) {
          optionsCalls += 1;
          return jsonResponse(
            optionsCalls === 1
              ? makeUploadOptions()
              : makeUploadOptions({
                  can_upload: false,
                  upload_disabled_reason: 'import_in_progress',
                }),
          );
        }
        if (url === UPLOAD_URL && init?.method === 'POST') {
          return jsonResponse(acceptedResponse, 202);
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    renderDialog();
    await screen.findByRole('checkbox', { name: 'Also save to ABC (GROUP_A)' });
    chooseFile(new File(['%PDF-1.4'], 'Supp.pdf', { type: 'application/pdf' }));
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));

    expect(
      await screen.findByText(/"Supp\.pdf" was accepted and is processing in the background/),
    ).toBeInTheDocument();
    await waitFor(() => expect(optionsCalls).toBe(2));
    expect(
      screen.queryByText("This paper's import is still running. You can add or remove files when it has finished."),
    ).not.toBeInTheDocument();
  });

  it('preserves empty eligible_groups from unauthorized_group, disables provider save/retry, and allows local-only upload', async () => {
    const submissions: Array<{ saveToProvider: string | null; groupId: string | null }> = [];
    let attempt = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === UPLOAD_OPTIONS_URL) {
          return jsonResponse(makeUploadOptions());
        }
        if (url === UPLOAD_URL && init?.method === 'POST') {
          attempt += 1;
          const formData = init.body as FormData;
          submissions.push({
            saveToProvider: (formData.get('save_to_provider') as string | null) ?? null,
            groupId: (formData.get('group_id') as string | null) ?? null,
          });
          if (attempt === 1) {
            return jsonResponse(
              {
                detail: {
                  error: 'unauthorized_group',
                  code: 'unauthorized_group',
                  message: 'No eligible ABC upload group is available for your account.',
                  can_retry_local_only: true,
                  eligible_groups: [],
                },
              },
              403,
            );
          }
          return jsonResponse(
            {
              status: 'ready',
              conversion_source: 'local_markdown',
              saved_to_provider: false,
              provider: null,
              provider_file_id: null,
              warnings: [],
              file: makeReadyViewerFile('Table_S4.csv'),
            },
            201,
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    renderDialog();
    await screen.findByRole('checkbox', { name: 'Also save to ABC (GROUP_A)' });
    chooseFile(new File(['a,b\n1,2\n'], 'Table_S4.csv', { type: 'text/csv' }));
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));

    expect(
      await screen.findByText('No eligible ABC upload group is available for your account.'),
    ).toBeInTheDocument();
    // Checkbox is unchecked and disabled (no fallback to stale GROUP_A), and Retry with ABC is disabled.
    const checkbox = screen.getByRole('checkbox', { name: 'Also save to ABC' });
    expect(checkbox).not.toBeChecked();
    expect(checkbox).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Retry with ABC' })).toBeDisabled();
    expect(
      screen.getByText(
        'No eligible upload group is available for ABC; this file will be stored locally in AI Curation.',
      ),
    ).toBeInTheDocument();

    // Local-only fallback remains available and submits save_to_provider='false' with no group_id.
    await userEvent.click(screen.getByRole('button', { name: 'Upload locally only' }));
    expect(await screen.findByText('"Table_S4.csv" was added to this paper.')).toBeInTheDocument();
    expect(submissions).toEqual([
      { saveToProvider: 'true', groupId: 'GROUP_A' },
      { saveToProvider: 'false', groupId: null },
    ]);
  });

  it('displays omitted-sheet banner when an uploaded spreadsheet skips failing worksheets', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === UPLOAD_OPTIONS_URL) {
          return jsonResponse(makeUploadOptions({
            provider_upload: {
              supported: false,
              available: false,
              provider: null,
              provider_short_label: null,
              provider_display_label: null,
              reference_curie: null,
              reference_source: null,
              eligible_groups: [],
              default_group: null,
              default_checked: false,
              unavailable_reason: 'no_reference_link',
            },
          }));
        }
        if (url === UPLOAD_URL && init?.method === 'POST') {
          return jsonResponse(
            {
              status: 'ready',
              conversion_source: 'local_markdown',
              saved_to_provider: false,
              provider: null,
              provider_file_id: null,
              warnings: [],
              file: {
                ...makeReadyViewerFile('Table_S5.xlsx'),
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
            },
            201,
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    renderDialog();
    await screen.findByText('Drop a supplemental file here or choose from your computer');
    chooseFile(
      new File(['fake-xlsx'], 'Table_S5.xlsx', {
        type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      }),
    );
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }));

    expect(await screen.findByText('"Table_S5.xlsx" was added to this paper.')).toBeInTheDocument();
    expect(screen.getByTestId('omitted-sheets-banner')).toBeInTheDocument();
    expect(screen.getByText('4 of 5 sheets included — 1 of 5 sheets skipped (row too wide)')).toBeInTheDocument();
    expect(screen.getByText('Sheet 3 of 5 (Raw_Counts) not included: row too wide')).toBeInTheDocument();
  });
});
