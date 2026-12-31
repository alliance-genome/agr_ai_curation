import { useCallback, useDeferredValue, useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import {
  CURATION_SESSION_SORT_FIELDS,
  CURATION_SESSION_STATUSES,
  CURATION_SORT_DIRECTIONS,
  type CurationSavedView,
  type CurationSessionFilters,
  type CurationSessionSortField,
  type CurationSessionStatus,
  type CurationSessionSummary,
  type CurationSortDirection,
} from '../types'
import { type InventoryFilterOption } from './inventoryPresentation'
import {
  useCurationSessionList,
  useCurationSessionStats,
} from './curationInventoryService'

const DEFAULT_SORT_BY: CurationSessionSortField = 'prepared_at'
const DEFAULT_SORT_DIRECTION: CurationSortDirection = 'desc'
const DEFAULT_PAGE_SIZE = 25
const INVENTORY_PAGE_CLAMP_STATE_KEY = 'inventoryPageClamp' as const

export function isInventoryPageClampState(value: unknown): boolean {
  return Boolean(
    value
    && typeof value === 'object'
    && (value as Record<string, unknown>)[INVENTORY_PAGE_CLAMP_STATE_KEY] === true
  )
}
const VALID_PAGE_SIZES = new Set([10, 25, 50, 100])
const VALID_STATUS_SET = new Set<string>(CURATION_SESSION_STATUSES)
const VALID_SORT_FIELD_SET = new Set<string>(CURATION_SESSION_SORT_FIELDS)
const VALID_SORT_DIRECTION_SET = new Set<string>(CURATION_SORT_DIRECTIONS)
const INVENTORY_MANAGED_QUERY_KEYS = [
  'page',
  'page_size',
  'sort',
  'dir',
  'status',
  'adapter_key',
  'tag',
  'flow_run_id',
  'document_id',
  'search',
  'prepared_from',
  'prepared_to',
  'last_worked_from',
  'last_worked_to',
  'saved_view_id',
] as const

const EMPTY_FILTERS: CurationSessionFilters = {
  statuses: [],
  adapter_keys: [],
  tags: [],
  flow_run_id: null,
  origin_session_id: null,
  document_id: null,
  search: null,
  prepared_between: null,
  last_worked_between: null,
  saved_view_id: null,
}

interface ParsedInventoryUrlState {
  baseFilters: CurationSessionFilters
  savedViewId: string | null
  search: string
  page: number
  pageSize: number
  sortBy: CurationSessionSortField
  sortDirection: CurationSortDirection
}

function dedupeStrings(values: string[]): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const raw of values) {
    const cleaned = raw.trim()
    if (!cleaned || seen.has(cleaned)) {
      continue
    }
    seen.add(cleaned)
    result.push(cleaned)
  }
  return result
}

function parsePositiveIntegerParam(value: string | null, fallback: number): number {
  if (!value || !/^\d+$/.test(value.trim())) {
    return fallback
  }
  const parsed = Number.parseInt(value.trim(), 10)
  return Number.isSafeInteger(parsed) && parsed >= 1 ? parsed : fallback
}

function parseInventoryUrlState(searchParams: URLSearchParams): ParsedInventoryUrlState {
  const statuses = dedupeStrings(searchParams.getAll('status')).filter(
    (value): value is CurationSessionStatus => VALID_STATUS_SET.has(value),
  )
  const adapterKeys = dedupeStrings(searchParams.getAll('adapter_key'))
  const tags = dedupeStrings(searchParams.getAll('tag'))
  const flowRunId = searchParams.get('flow_run_id')?.trim() || null
  const documentId = searchParams.get('document_id')?.trim() || null
  const search = searchParams.get('search')?.trim() || ''
  const savedViewId = searchParams.get('saved_view_id')?.trim() || null

  const preparedFrom = searchParams.get('prepared_from')?.trim() || null
  const preparedTo = searchParams.get('prepared_to')?.trim() || null
  const lastWorkedFrom = searchParams.get('last_worked_from')?.trim() || null
  const lastWorkedTo = searchParams.get('last_worked_to')?.trim() || null

  const page = parsePositiveIntegerParam(searchParams.get('page'), 1)
  const parsedPageSize = parsePositiveIntegerParam(searchParams.get('page_size'), DEFAULT_PAGE_SIZE)
  const pageSize = VALID_PAGE_SIZES.has(parsedPageSize) ? parsedPageSize : DEFAULT_PAGE_SIZE

  const rawSort = searchParams.get('sort')?.trim() || ''
  const sortBy: CurationSessionSortField = VALID_SORT_FIELD_SET.has(rawSort)
    ? (rawSort as CurationSessionSortField)
    : DEFAULT_SORT_BY

  const rawDir = searchParams.get('dir')?.trim() || ''
  const sortDirection: CurationSortDirection = VALID_SORT_DIRECTION_SET.has(rawDir)
    ? (rawDir as CurationSortDirection)
    : DEFAULT_SORT_DIRECTION

  return {
    baseFilters: {
      statuses,
      adapter_keys: adapterKeys,
      tags,
      flow_run_id: flowRunId,
      origin_session_id: null,
      document_id: documentId,
      search: search || null,
      prepared_between: preparedFrom || preparedTo
        ? { from_at: preparedFrom, to_at: preparedTo }
        : null,
      last_worked_between: lastWorkedFrom || lastWorkedTo
        ? { from_at: lastWorkedFrom, to_at: lastWorkedTo }
        : null,
      saved_view_id: null,
    },
    savedViewId,
    search,
    page,
    pageSize,
    sortBy,
    sortDirection,
  }
}

function writeInventoryUrlState(
  previousParams: URLSearchParams,
  state: ParsedInventoryUrlState,
): URLSearchParams {
  const nextParams = new URLSearchParams(previousParams)
  for (const key of INVENTORY_MANAGED_QUERY_KEYS) {
    nextParams.delete(key)
  }

  for (const status of state.baseFilters.statuses ?? []) {
    nextParams.append('status', status)
  }
  for (const adapterKey of state.baseFilters.adapter_keys ?? []) {
    nextParams.append('adapter_key', adapterKey)
  }
  for (const tag of state.baseFilters.tags ?? []) {
    nextParams.append('tag', tag)
  }
  if (state.baseFilters.flow_run_id) {
    nextParams.set('flow_run_id', state.baseFilters.flow_run_id)
  }
  if (state.baseFilters.document_id) {
    nextParams.set('document_id', state.baseFilters.document_id)
  }
  if (state.search.trim()) {
    nextParams.set('search', state.search.trim())
  }
  if (state.baseFilters.prepared_between?.from_at) {
    nextParams.set('prepared_from', state.baseFilters.prepared_between.from_at)
  }
  if (state.baseFilters.prepared_between?.to_at) {
    nextParams.set('prepared_to', state.baseFilters.prepared_between.to_at)
  }
  if (state.baseFilters.last_worked_between?.from_at) {
    nextParams.set('last_worked_from', state.baseFilters.last_worked_between.from_at)
  }
  if (state.baseFilters.last_worked_between?.to_at) {
    nextParams.set('last_worked_to', state.baseFilters.last_worked_between.to_at)
  }
  if (state.savedViewId) {
    nextParams.set('saved_view_id', state.savedViewId)
  }
  if (state.sortBy !== DEFAULT_SORT_BY) {
    nextParams.set('sort', state.sortBy)
  }
  if (state.sortDirection !== DEFAULT_SORT_DIRECTION) {
    nextParams.set('dir', state.sortDirection)
  }
  if (state.pageSize !== DEFAULT_PAGE_SIZE) {
    nextParams.set('page_size', String(state.pageSize))
  }
  if (state.page > 1) {
    nextParams.set('page', String(state.page))
  }

  return nextParams
}

function buildManagedSearchKey(searchParams: URLSearchParams): string {
  const managed = new URLSearchParams()
  for (const key of INVENTORY_MANAGED_QUERY_KEYS) {
    for (const value of searchParams.getAll(key)) {
      managed.append(key, value)
    }
  }
  return managed.toString()
}

function toggleValue<T extends string>(values: T[], value: T): T[] {
  return values.includes(value)
    ? values.filter((currentValue) => currentValue !== value)
    : [...values, value]
}

function defaultSortDirectionForField(field: CurationSessionSortField): CurationSortDirection {
  if (field === 'prepared_at' || field === 'last_worked_at' || field === 'validation' || field === 'evidence') {
    return 'desc'
  }

  return 'asc'
}

function normalizeFilters(filters?: CurationSessionFilters): CurationSessionFilters {
  return {
    statuses: [...(filters?.statuses ?? [])],
    adapter_keys: [...(filters?.adapter_keys ?? [])],
    tags: [...(filters?.tags ?? [])],
    flow_run_id: filters?.flow_run_id ?? null,
    origin_session_id: null,
    document_id: filters?.document_id ?? null,
    search: filters?.search?.trim() || null,
    prepared_between: filters?.prepared_between
      ? {
          from_at: filters.prepared_between.from_at ?? null,
          to_at: filters.prepared_between.to_at ?? null,
        }
      : null,
    last_worked_between: filters?.last_worked_between
      ? {
          from_at: filters.last_worked_between.from_at ?? null,
          to_at: filters.last_worked_between.to_at ?? null,
        }
      : null,
    saved_view_id: null,
  }
}

function buildAdapterOptions(sessions: CurationSessionSummary[]): InventoryFilterOption[] {
  const optionsByKey = new Map<string, InventoryFilterOption>()

  sessions.forEach((session) => {
    if (!optionsByKey.has(session.adapter.adapter_key)) {
      optionsByKey.set(session.adapter.adapter_key, {
        key: session.adapter.adapter_key,
        label: session.adapter.display_label || session.adapter.adapter_key,
        colorToken: session.adapter.color_token,
      })
    }
  })

  return Array.from(optionsByKey.values())
}

function mergeOptions(
  existingOptions: InventoryFilterOption[],
  nextOptions: InventoryFilterOption[]
): InventoryFilterOption[] {
  const merged = new Map(existingOptions.map((option) => [option.key, option]))

  nextOptions.forEach((option) => {
    merged.set(option.key, merged.get(option.key) || option)
  })

  return Array.from(merged.values()).sort((left, right) => left.label.localeCompare(right.label))
}

function ensureSelectedOptions(
  options: InventoryFilterOption[],
  selectedKeys: string[]
): InventoryFilterOption[] {
  const merged = new Map(options.map((option) => [option.key, option]))

  selectedKeys.forEach((selectedKey) => {
    if (!merged.has(selectedKey)) {
      merged.set(selectedKey, {
        key: selectedKey,
        label: selectedKey,
        colorToken: null,
      })
    }
  })

  return Array.from(merged.values()).sort((left, right) => left.label.localeCompare(right.label))
}

function hasActiveFilters(filters: CurationSessionFilters, searchInput: string): boolean {
  return (
    (filters.statuses?.length ?? 0) > 0 ||
    (filters.adapter_keys?.length ?? 0) > 0 ||
    (filters.tags?.length ?? 0) > 0 ||
    Boolean(filters.flow_run_id) ||
    Boolean(filters.origin_session_id) ||
    Boolean(filters.document_id) ||
    Boolean(filters.prepared_between?.from_at || filters.prepared_between?.to_at) ||
    Boolean(filters.last_worked_between?.from_at || filters.last_worked_between?.to_at) ||
    searchInput.trim().length > 0
  )
}

export function useCurationInventory() {
  const [searchParams, setSearchParams] = useSearchParams()
  const managedSearchKey = buildManagedSearchKey(searchParams)
  const urlState = useMemo(
    () => parseInventoryUrlState(new URLSearchParams(managedSearchKey)),
    [managedSearchKey],
  )
  const [searchInput, setSearchInput] = useState(urlState.search)
  const deferredSearchInput = useDeferredValue(searchInput)
  const [knownAdapterOptions, setKnownAdapterOptions] = useState<InventoryFilterOption[]>([])
  const [knownFlowRunLabels, setKnownFlowRunLabels] = useState<Record<string, string>>({})

  useEffect(() => {
    setSearchInput((currentValue) => (
      currentValue.trim() === urlState.search ? currentValue : urlState.search
    ))
  }, [urlState.search])

  const updateInventoryUrlState = useCallback(
    (
      updater: (currentState: ParsedInventoryUrlState) => ParsedInventoryUrlState,
      options?: { state?: unknown },
    ) => {
      setSearchParams(
        (previousParams) => {
          const currentState = parseInventoryUrlState(previousParams)
          return writeInventoryUrlState(previousParams, updater(currentState))
        },
        {
          replace: true,
          ...(options?.state !== undefined ? { state: options.state } : {}),
        },
      )
    },
    [setSearchParams],
  )

  const {
    baseFilters,
    savedViewId,
    page,
    pageSize,
    sortBy,
    sortDirection,
  } = urlState

  const search = deferredSearchInput.trim()
  const filters: CurationSessionFilters = {
    ...baseFilters,
    search: search || null,
    saved_view_id: savedViewId,
  }
  const statsFilters: CurationSessionFilters = {
    ...filters,
    statuses: [],
  }

  const listQuery = useCurationSessionList({
    filters,
    sort_by: sortBy,
    sort_direction: sortDirection,
    page,
    page_size: pageSize,
    ...(filters.flow_run_id ? { group_by_flow_run: true } : {}),
  })

  const statsQuery = useCurationSessionStats({
    filters: statsFilters,
  })

  useEffect(() => {
    const sessions = listQuery.data?.sessions ?? []
    if (sessions.length === 0) {
      return
    }

    setKnownAdapterOptions((currentOptions) => mergeOptions(currentOptions, buildAdapterOptions(sessions)))
  }, [listQuery.data?.sessions])

  useEffect(() => {
    const groups = listQuery.data?.flow_run_groups ?? []
    if (groups.length === 0) {
      return
    }
    setKnownFlowRunLabels((current) => {
      let changed = false
      const next = { ...current }
      for (const group of groups) {
        if (group.flow_run_id && group.display_label && next[group.flow_run_id] !== group.display_label) {
          next[group.flow_run_id] = group.display_label
          changed = true
        }
      }
      return changed ? next : current
    })
  }, [listQuery.data?.flow_run_groups])

  const statuses = baseFilters.statuses ?? []
  const adapterKeys = baseFilters.adapter_keys ?? []
  const flowRunId = baseFilters.flow_run_id ?? null
  const flowRunLabel = flowRunId
    ? (
        listQuery.data?.flow_run_groups?.find((group) => group.flow_run_id === flowRunId)?.display_label
        ?? knownFlowRunLabels[flowRunId]
        ?? flowRunId
      )
    : null
  const adapterOptions = ensureSelectedOptions(knownAdapterOptions, adapterKeys)
  const pageInfo = listQuery.data?.page_info
  const isPageClamping = Boolean(
    !listQuery.isFetching
    && !listQuery.isPlaceholderData
    && pageInfo
    && page > 1
    && pageInfo.total_pages > 0
    && page > pageInfo.total_pages
  )

  useEffect(() => {
    if (!isPageClamping || !pageInfo) {
      return
    }
    updateInventoryUrlState(
      (currentState) => ({
        ...currentState,
        page: pageInfo.total_pages,
      }),
      { state: { [INVENTORY_PAGE_CLAMP_STATE_KEY]: true } },
    )
  }, [isPageClamping, pageInfo, updateInventoryUrlState])

  function applyManualFilterChange(
    updater: (currentFilters: CurationSessionFilters) => CurationSessionFilters
  ) {
    updateInventoryUrlState((currentState) => {
      const nextFilters = updater(currentState.baseFilters)
      return {
        ...currentState,
        page: 1,
        savedViewId: null,
        baseFilters: nextFilters,
        search: nextFilters.search?.trim() || '',
      }
    })
  }

  function toggleStatus(status: CurationSessionStatus) {
    applyManualFilterChange((currentFilters) => ({
      ...currentFilters,
      statuses: toggleValue(currentFilters.statuses ?? [], status),
    }))
  }

  function clearStatuses() {
    applyManualFilterChange((currentFilters) => ({
      ...currentFilters,
      statuses: [],
    }))
  }

  function setAdapterKeys(nextAdapterKeys: string[]) {
    applyManualFilterChange((currentFilters) => ({
      ...currentFilters,
      adapter_keys: [...nextAdapterKeys],
    }))
  }

  function clearAdapterKeys() {
    applyManualFilterChange((currentFilters) => ({
      ...currentFilters,
      adapter_keys: [],
    }))
  }

  function setFlowRunId(nextFlowRunId: string | null) {
    const normalized = nextFlowRunId?.trim() || null
    applyManualFilterChange((currentFilters) => ({
      ...currentFilters,
      flow_run_id: normalized,
    }))
  }

  function clearFlowRunId() {
    setFlowRunId(null)
  }

  function clearAllFilters() {
    setSearchInput('')
    updateInventoryUrlState((currentState) => ({
      ...currentState,
      page: 1,
      savedViewId: null,
      baseFilters: EMPTY_FILTERS,
      search: '',
    }))
  }

  function clearSavedViewSelection() {
    updateInventoryUrlState((currentState) => ({
      ...currentState,
      savedViewId: null,
    }))
  }

  function handleSearchChange(nextValue: string) {
    setSearchInput(nextValue)
    const trimmed = nextValue.trim()
    updateInventoryUrlState((currentState) => ({
      ...currentState,
      page: 1,
      savedViewId: null,
      search: trimmed,
      baseFilters: {
        ...currentState.baseFilters,
        search: trimmed || null,
      },
    }))
  }

  function handleSortChange(field: CurationSessionSortField) {
    updateInventoryUrlState((currentState) => ({
      ...currentState,
      page: 1,
      savedViewId: null,
      sortBy: field,
      sortDirection:
        currentState.sortBy === field
          ? currentState.sortDirection === 'asc'
            ? 'desc'
            : 'asc'
          : defaultSortDirectionForField(field),
    }))
  }

  function handlePageChange(nextPage: number) {
    const normalized = Number.isInteger(nextPage) && nextPage >= 1 ? nextPage : 1
    updateInventoryUrlState((currentState) => ({
      ...currentState,
      page: normalized,
    }))
  }

  function handlePageSizeChange(nextPageSize: number) {
    const normalized = VALID_PAGE_SIZES.has(nextPageSize) ? nextPageSize : DEFAULT_PAGE_SIZE
    updateInventoryUrlState((currentState) => ({
      ...currentState,
      page: 1,
      pageSize: normalized,
    }))
  }

  function applySavedView(savedView: CurationSavedView) {
    const nextFilters = normalizeFilters(savedView.filters)
    const nextSearch = nextFilters.search ?? ''
    setSearchInput(nextSearch)
    updateInventoryUrlState((currentState) => ({
      ...currentState,
      page: 1,
      savedViewId: savedView.view_id,
      baseFilters: nextFilters,
      search: nextSearch,
      sortBy: savedView.sort_by,
      sortDirection: savedView.sort_direction,
    }))
  }

  return {
    statuses,
    adapterKeys,
    flowRunId,
    flowRunLabel,
    searchInput,
    page,
    pageSize,
    sortBy,
    sortDirection,
    pageInfo,
    isPageClamping,
    adapterOptions,
    filters,
    savedViewId,
    listQuery,
    statsQuery,
    hasActiveFilters: hasActiveFilters(baseFilters, searchInput),
    toggleStatus,
    clearStatuses,
    setAdapterKeys,
    clearAdapterKeys,
    setFlowRunId,
    clearFlowRunId,
    clearAllFilters,
    clearSavedViewSelection,
    applySavedView,
    handleSearchChange,
    handleSortChange,
    handlePageChange,
    handlePageSizeChange,
  }
}
