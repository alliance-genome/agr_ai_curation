import { describe, expect, it } from 'vitest';

import type { ViewerFile } from '@/components/pdfViewer/viewerFiles';
import {
  formatFileReadItemLabel,
  formatFilesReadSummary,
  formatRunCountSummary,
  getSetupSkipWarning,
  parseDocumentProvenanceMap,
  parseOptionalFilesRead,
  parseOptionalSelectedFileIds,
  reconcileSelectedFileIds,
  selectFileIdsForShortcut,
} from './batchReadingHelpers';

function makeViewerFile(overrides: Partial<ViewerFile> & Pick<ViewerFile, 'file_id' | 'role' | 'display_name' | 'tab_order'>): ViewerFile {
  return {
    display_mode: 'local_pdf',
    status: 'ready',
    page_count: 5,
    content_url: `/api/pdf-viewer/documents/doc-1/files/${overrides.file_id}/content`,
    download_url: `/api/weaviate/documents/doc-1/files/${overrides.file_id}/download`,
    text_url: null,
    ...overrides,
  };
}

const mainFile = makeViewerFile({ file_id: 'f-main', role: 'main', display_name: 'paper.pdf', tab_order: 0 });
const supp1 = makeViewerFile({ file_id: 'f-supp-1', role: 'supplement', display_name: 'Table_S1.xlsx', tab_order: 1 });
const supp2 = makeViewerFile({ file_id: 'f-supp-2', role: 'supplement', display_name: 'Figure_S2.pdf', tab_order: 2 });

describe('batchReadingHelpers', () => {
  it('computes shortcut selections without falling back to main paper under supplements_only', () => {
    const multiFiles = [mainFile, supp1, supp2];
    const singleFile = [mainFile];
    const suppOnlyFiles = [supp1];

    expect(selectFileIdsForShortcut(multiFiles, 'all')).toEqual(['f-main', 'f-supp-1', 'f-supp-2']);
    expect(selectFileIdsForShortcut(multiFiles, 'main_only')).toEqual(['f-main']);
    expect(selectFileIdsForShortcut(multiFiles, 'supplements_only')).toEqual(['f-supp-1', 'f-supp-2']);

    expect(selectFileIdsForShortcut(singleFile, 'main_only')).toEqual(['f-main']);
    expect(selectFileIdsForShortcut(singleFile, 'supplements_only')).toEqual([]);

    expect(selectFileIdsForShortcut(suppOnlyFiles, 'main_only')).toEqual([]);
  });

  it('defaults newly loaded papers to all ready files and preserves existing selections in canonical order', () => {
    const multiFiles = [mainFile, supp1, supp2];
    expect(reconcileSelectedFileIds(multiFiles, undefined)).toEqual(['f-main', 'f-supp-1', 'f-supp-2']);
    expect(reconcileSelectedFileIds(multiFiles, ['f-supp-2', 'f-main', 'f-removed'])).toEqual(['f-main', 'f-supp-2']);
    expect(reconcileSelectedFileIds(multiFiles, [])).toEqual([]);
  });

  it('distinguishes supplements-only empty warning from manual empty selection warning', () => {
    expect(getSetupSkipWarning([mainFile], ['f-main'], false)).toBeNull();
    expect(getSetupSkipWarning([mainFile], [], true)).toBe('Will be skipped — no supplements');
    expect(getSetupSkipWarning([mainFile], [], false)).toBe('Will be skipped — no files selected');
    expect(getSetupSkipWarning([mainFile, supp1], [], false)).toBe('Will be skipped — no files selected');
  });

  it('formats run count summary with and without skipped papers', () => {
    expect(formatRunCountSummary(3, 3)).toBe('Running 3 of 3');
    expect(formatRunCountSummary(2, 3)).toBe('Running 2 of 3 (1 skipped)');
    expect(formatRunCountSummary(0, 2)).toBe('Running 0 of 2 (2 skipped)');
  });

  it('formats compact Read summaries and removed file item labels', () => {
    expect(formatFilesReadSummary([
      { file_id: 'f-main', file_name: 'paper.pdf', role: 'main' },
    ])).toBe('Read: Main paper');

    expect(formatFilesReadSummary([
      { file_id: 'f-main', file_name: 'paper.pdf', role: 'main' },
      { file_id: 'f-s1', file_name: 'Table_S1.xlsx', role: 'supplement' },
      { file_id: 'f-s2', file_name: 'Table_S2.xlsx', role: 'supplement', removed: true },
    ])).toBe('Read: Main paper + 2 supplements');

    expect(formatFilesReadSummary([
      { file_id: 'f-s1', file_name: 'Table_S1.xlsx', role: 'supplement' },
    ])).toBe('Read: 1 supplement');

    expect(formatFilesReadSummary([
      { file_id: 'f-s1', file_name: 'Table_S1.xlsx', role: 'supplement' },
      { file_id: 'f-s2', file_name: 'Table_S2.xlsx', role: 'supplement' },
    ])).toBe('Read: 2 supplements');

    expect(formatFilesReadSummary([
      { file_id: 'f-1', file_name: 'legacy.pdf', role: null },
    ])).toBe('Read: 1 file');

    expect(formatFileReadItemLabel({ file_name: 'Table_S1.xlsx', removed: false })).toBe('Table_S1.xlsx');
    expect(formatFileReadItemLabel({ file_name: 'Table_S2.xlsx', removed: true })).toBe('Table_S2.xlsx (removed)');
    expect(formatFileReadItemLabel({ file_name: '', removed: true })).toBe('Unnamed file (removed)');
  });

  it('validates optional provenance fields and rejects corrupted payloads', () => {
    expect(parseOptionalSelectedFileIds(['f-1'], 'test')).toEqual(['f-1']);
    expect(() => parseOptionalSelectedFileIds([123], 'test')).toThrow('corrupted selected_file_ids');

    expect(parseOptionalFilesRead([
      { file_id: 'f-1', file_name: 'paper.pdf', role: 'main', removed: false },
    ], 'test')).toHaveLength(1);
    expect(() => parseOptionalFilesRead([{ file_id: '', file_name: 'paper.pdf' }], 'test')).toThrow('corrupted files_read');

    const map = parseDocumentProvenanceMap(
      {
        'doc-1': {
          status: 'skipped',
          selected_file_ids: [],
          files_read: null,
          skip_reason: 'No files selected',
        },
        'doc-2': {
          status: 'processing',
        },
      },
      'BATCH_STATUS',
      ['pending', 'processing', 'completed', 'failed', 'skipped', 'review_pending', 'review_exhausted', 'interrupted'],
    );
    expect(map?.['doc-1']).toEqual({
      status: 'skipped',
      selected_file_ids: [],
      files_read: null,
      skip_reason: 'No files selected',
    });
    expect(Object.prototype.hasOwnProperty.call(map?.['doc-1'], 'files_read')).toBe(true);
    expect(map?.['doc-2']).toEqual({ status: 'processing' });
    expect(Object.prototype.hasOwnProperty.call(map?.['doc-2'], 'files_read')).toBe(false);
    expect(Object.prototype.hasOwnProperty.call(map?.['doc-2'], 'skip_reason')).toBe(false);
    expect(() => parseDocumentProvenanceMap(
      { 'doc-1': { status: 'invalid' } },
      'BATCH_STATUS',
      ['pending', 'skipped'],
    )).toThrow('corrupted document_provenance status');
  });
});
