import { useDeferredValue, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import type {
  CurationSavedView,
  CurationSessionFilters,
  CurationSessionSortField,
  CurationSessionStatus,
  CurationSessionSummary,
  CurationSortDirection,
} from '../types'
import { type InventoryFilterOption } from './inventoryPresentation'
import {
  useCurationSessionList,
  useCurationSessionStats,
} from './curationInventoryService'

const DEFAULT_SORT_BY: CurationSessionSortField = 'prepared_at'
const DEFAULT_SORT_DIRECTION: CurationSortDirection = 'desc'
const DEFAULT_PAGE_SIZE = 25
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
  const urlFlowRunId = searchParams.get('flow_run_id')?.trim() || null
  const [baseFilters, setBaseFilters] = useState<CurationSessionFilters>(() => ({
    ...EMPTY_FILTERS,
    flow_run_id: urlFlowRunId,
  }))
  const [savedViewId, setSavedViewId] = useState<string | null>(null)
  const [searchInput, setSearchInput] = useState('')
  const deferredSearchInput = useDeferredValue(searchInput)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE)
  const [sortBy, setSortBy] = useState<CurationSessionSortField>(DEFAULT_SORT_BY)
  const [sortDirection, setSortDirection] = useState<CurationSortDirection>(DEFAULT_SORT_DIRECTION)
  const [knownAdapterOptions, setKnownAdapterOptions] = useState<InventoryFilterOption[]>([])
  const [knownFlowRunLabels, setKnownFlowRunLabels] = useState<Record<string, string>>({})

  useEffect(() => {
    setBaseFilters((currentFilters) => {
      if ((currentFilters.flow_run_id ?? null) === urlFlowRunId) {
        return currentFilters
      }
      return {
        ...currentFilters,
        flow_run_id: urlFlowRunId,
      }
    })
    setPage(1)
  }, [urlFlowRunId])

  const syncFlowRunSearchParam = (nextFlowRunId: string | null) => {
    const normalized = nextFlowRunId?.trim() || null
    const current = searchParams.get('flow_run_id')?.trim() || null
    if (current === normalized) {
      return
    }
    setSearchParams(
      (previousParams) => {
        const nextParams = new URLSearchParams(previousParams)
        if (normalized) {
          nextParams.set('flow_run_id', normalized)
        } else {
          nextParams.delete('flow_run_id')
        }
        return nextParams
      },
      { replace: true },
    )
  }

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

  function applyManualFilterChange(
    updater: (currentFilters: CurationSessionFilters) => CurationSessionFilters
  ) {
    setPage(1)
    setSavedViewId(null)
    setBaseFilters((currentFilters) => updater(currentFilters))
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
    syncFlowRunSearchParam(normalized)
  }

  function clearFlowRunId() {
    setFlowRunId(null)
  }

  function clearAllFilters() {
    setPage(1)
    setSavedViewId(null)
    setBaseFilters(EMPTY_FILTERS)
    setSearchInput('')
    syncFlowRunSearchParam(null)
  }

  function clearSavedViewSelection() {
    setSavedViewId(null)
  }

  function handleSearchChange(nextValue: string) {
    setPage(1)
    setSavedViewId(null)
    setSearchInput(nextValue)
    setBaseFilters((currentFilters) => ({
      ...currentFilters,
      search: nextValue.trim() || null,
    }))
  }

  function handleSortChange(field: CurationSessionSortField) {
    setPage(1)
    setSavedViewId(null)

    if (sortBy === field) {
      setSortDirection((currentDirection) => currentDirection === 'asc' ? 'desc' : 'asc')
      return
    }

    setSortBy(field)
    setSortDirection(defaultSortDirectionForField(field))
  }

  function handlePageChange(nextPage: number) {
    setPage(nextPage)
  }

  function handlePageSizeChange(nextPageSize: number) {
    setPage(1)
    setPageSize(nextPageSize)
  }

  function applySavedView(savedView: CurationSavedView) {
    const nextFilters = normalizeFilters(savedView.filters)
    setPage(1)
    setSavedViewId(savedView.view_id)
    setBaseFilters(nextFilters)
    setSearchInput(nextFilters.search ?? '')
    setSortBy(savedView.sort_by)
    setSortDirection(savedView.sort_direction)
    syncFlowRunSearchParam(nextFilters.flow_run_id ?? null)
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
