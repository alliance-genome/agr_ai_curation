import { beforeEach, describe, expect, it } from 'vitest'

import {
  DOCUMENT_TABLE_PREFERENCES_VERSION,
  getDocumentTablePreferencesStorageKey,
  loadDocumentTablePreferences,
  normalizeDocumentTablePreferences,
  reorderDocumentTableColumns,
  saveDocumentTablePreferences,
} from './documentTablePreferences'

const COLUMN_FIELDS = ['filename', 'sourceAndFiles', 'processingStatus', 'creationDate'] as const

describe('documentTablePreferences', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  it('drops stale and malformed fields while appending current columns', () => {
    const normalized = normalizeDocumentTablePreferences({
      version: DOCUMENT_TABLE_PREFERENCES_VERSION,
      columnVisibilityModel: {
        processingStatus: false,
        filename: true,
        removedColumn: false,
      },
      columnOrder: ['processingStatus', 'removedColumn', 'processingStatus', 'filename'],
      columnSizing: {
        processingStatus: 220,
        removedColumn: 400,
        creationDate: -1,
      },
      density: 'compact',
    }, COLUMN_FIELDS)

    expect(normalized).toEqual({
      version: DOCUMENT_TABLE_PREFERENCES_VERSION,
      columnVisibilityModel: { processingStatus: false },
      columnOrder: ['processingStatus', 'filename', 'sourceAndFiles', 'creationDate'],
      columnSizing: { processingStatus: 220 },
      density: 'compact',
    })
  })

  it('falls back to defaults when the stored schema version is unsupported', () => {
    localStorage.setItem(
      getDocumentTablePreferencesStorageKey('curator-1'),
      JSON.stringify({
        version: 99,
        columnVisibilityModel: { processingStatus: false },
        columnOrder: ['processingStatus'],
      }),
    )

    expect(loadDocumentTablePreferences('curator-1', COLUMN_FIELDS)).toEqual({
      version: DOCUMENT_TABLE_PREFERENCES_VERSION,
      columnVisibilityModel: {},
      columnOrder: ['filename', 'sourceAndFiles', 'processingStatus', 'creationDate'],
      columnSizing: {},
      density: 'standard',
    })
  })

  it('resets stale version 1 preferences with retired columns cleanly to the new defaults', () => {
    localStorage.setItem(
      getDocumentTablePreferencesStorageKey('curator-1'),
      JSON.stringify({
        version: 1,
        columnVisibilityModel: { filename: false, title: false, vectorCount: false },
        columnOrder: ['actions', 'title', 'chunkCount', 'filename'],
        columnSizing: { filename: 160, sourceProvenance: 320 },
        density: 'compact',
      }),
    )

    expect(loadDocumentTablePreferences('curator-1', COLUMN_FIELDS)).toEqual({
      version: DOCUMENT_TABLE_PREFERENCES_VERSION,
      columnVisibilityModel: {},
      columnOrder: ['filename', 'sourceAndFiles', 'processingStatus', 'creationDate'],
      columnSizing: {},
      density: 'standard',
    })
  })

  it('preserves current version preferences while defaulting newly added fields', () => {
    localStorage.setItem(
      getDocumentTablePreferencesStorageKey('curator-1'),
      JSON.stringify({
        version: DOCUMENT_TABLE_PREFERENCES_VERSION,
        columnVisibilityModel: { processingStatus: false },
        columnOrder: ['creationDate', 'filename', 'sourceAndFiles', 'processingStatus'],
      }),
    )

    expect(loadDocumentTablePreferences('curator-1', COLUMN_FIELDS)).toEqual({
      version: DOCUMENT_TABLE_PREFERENCES_VERSION,
      columnVisibilityModel: { processingStatus: false },
      columnOrder: ['creationDate', 'filename', 'sourceAndFiles', 'processingStatus'],
      columnSizing: {},
      density: 'standard',
    })
  })

  it('normalizes preferences before saving', () => {
    const saved = saveDocumentTablePreferences('curator-1', {
      version: DOCUMENT_TABLE_PREFERENCES_VERSION,
      columnVisibilityModel: { processingStatus: false, stale: false },
      columnOrder: ['creationDate', 'stale', 'filename', 'sourceAndFiles', 'processingStatus'],
      columnSizing: { creationDate: 280, stale: 900 },
      density: 'compact',
    }, COLUMN_FIELDS)

    expect(saved.columnOrder).toEqual(['creationDate', 'filename', 'sourceAndFiles', 'processingStatus'])
    expect(saved.columnSizing).toEqual({ creationDate: 280 })
    expect(JSON.parse(
      localStorage.getItem(getDocumentTablePreferencesStorageKey('curator-1')) ?? '{}',
    )).toEqual(saved)
  })

  it('reorders by the drag index delta so injected grid columns do not skew the result', () => {
    expect(reorderDocumentTableColumns(COLUMN_FIELDS, 'creationDate', 4, 1)).toEqual([
      'creationDate',
      'filename',
      'sourceAndFiles',
      'processingStatus',
    ])
  })
})
