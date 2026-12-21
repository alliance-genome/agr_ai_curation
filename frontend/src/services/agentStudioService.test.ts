import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  AgentStudioStreamProtocolError,
  cloneAgentToWorkshop,
  createAgentStudioSession,
  createFlow,
  createCustomAgent,
  fetchAgentTemplates,
  fetchAgentStudioHistoryList,
  fetchAgentStudioSessionDetail,
  listFlows,
  listCustomAgents,
  listToolIdeaRequests,
  parseAgentStudioChatEvent,
  setCustomAgentVisibility,
  submitToolIdeaRequest,
  streamOpusChat,
  stopAgentStudioChat,
  updateCustomAgent,
  listAgentExecutionRevisions,
  getAgentExecutionRevision,
  restoreAgentExecutionRevision,
  updateFlow,
  validateFlowDraft,
  selectFlowRevision,
} from './agentStudioService'
import { logger } from './logger'

const mockFetch = vi.fn()
global.fetch = mockFetch

describe('agentStudioService', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('stops only the specified Studio turn and reports cancellation failures', async () => {
    mockFetch.mockResolvedValueOnce({ ok: true })
    await stopAgentStudioChat('session-1', 'turn-2')
    expect(mockFetch).toHaveBeenCalledWith('/api/agent-studio/chat/stop', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ session_id: 'session-1', turn_id: 'turn-2' }),
    }))
    mockFetch.mockResolvedValueOnce({ ok: false, status: 409 })
    await expect(stopAgentStudioChat('session-1', 'old-turn')).resolves.toBeUndefined()
    mockFetch.mockResolvedValueOnce({ ok: false, status: 503 })
    await expect(stopAgentStudioChat('session-1', 'turn-2')).rejects.toThrow('Could not stop AI Chat')
  })

  it('returns canonical group options with available workshop templates', async () => {
    const responseBody = {
      templates: [{
        agent_id: 'gene',
        name: 'Gene Specialist',
        icon: 'G',
        model_id: 'gpt-6.1-sol',
        tool_ids: [],
        allowed_group_ids: ['GROUP_A'],
      }],
      group_options: [{ group_id: 'GROUP_A', name: 'Group A' }],
    }
    mockFetch.mockResolvedValueOnce({ ok: true, json: async () => responseBody })

    await expect(fetchAgentTemplates()).resolves.toEqual(responseBody)
    expect(mockFetch).toHaveBeenCalledWith('/api/agent-studio/agents/templates')
  })

  it('createAgentStudioSession posts the agent_studio chat kind to the shared session endpoint', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        session_id: 'agent-studio-session-123',
        created_at: '2026-04-23T00:00:00Z',
        updated_at: '2026-04-23T00:00:00Z',
      }),
    })

    const result = await createAgentStudioSession()

    expect(mockFetch).toHaveBeenCalledWith(
      '/api/chat/session',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_kind: 'agent_studio' }),
      }),
    )
    expect(result.session_id).toBe('agent-studio-session-123')
  })

  it('fetchAgentStudioHistoryList scopes the shared history list to agent_studio', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          chat_kind: 'agent_studio',
          total_sessions: 0,
          limit: 20,
          query: null,
          document_id: null,
          next_cursor: null,
          sessions: [],
        }),
        {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        },
      ),
    )

    await fetchAgentStudioHistoryList({ query: ' prompt tuning ' })

    const [url, init] = mockFetch.mock.calls[0]
    expect(String(url)).toBe('/api/chat/history?chat_kind=agent_studio&query=prompt+tuning')
    expect(init?.credentials).toBe('include')
  })

  it('fetchAgentStudioSessionDetail scopes transcript detail reads to agent_studio', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          session: {
            session_id: 'agent-studio-session-123',
            chat_kind: 'agent_studio',
            created_at: '2026-04-23T00:00:00Z',
            updated_at: '2026-04-23T00:00:00Z',
            recent_activity_at: '2026-04-23T00:00:00Z',
          },
          active_document: null,
          messages: [],
          message_limit: 50,
          next_message_cursor: null,
        }),
        {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        },
      ),
    )

    await fetchAgentStudioSessionDetail({
      sessionId: 'agent-studio-session-123',
      messageLimit: 50,
    })

    const [url, init] = mockFetch.mock.calls[0]
    expect(String(url)).toBe(
      '/api/chat/history/agent-studio-session-123?chat_kind=agent_studio&message_limit=50',
    )
    expect(init?.credentials).toBe('include')
  })

  it('listCustomAgents sends template_source query param when provided', async () => {
    const responseBody = {
      custom_agents: [{ inherited_allowed_group_ids: ['GROUP_A'] }],
      total: 1,
    }
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => responseBody,
    })

    await expect(listCustomAgents('gene')).resolves.toEqual(responseBody)

    expect(mockFetch).toHaveBeenCalledWith('/api/agent-studio/custom-agents?template_source=gene')
  })

  it('listCustomAgents omits query params when template_source is not provided', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ custom_agents: [], total: 0 }),
    })

    await listCustomAgents()

    expect(mockFetch).toHaveBeenCalledWith('/api/agent-studio/custom-agents')
  })

  it('createCustomAgent sends template_source and does not require parent_agent_id', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        id: '11111111-1111-1111-1111-111111111111',
        agent_id: 'ca_11111111-1111-1111-1111-111111111111',
        user_id: 1,
        template_source: 'gene',
        name: 'My Agent',
        description: null,
        custom_prompt: 'Prompt',
        group_prompt_overrides: {},
        icon: '🔧',
        include_group_rules: true,
        model_id: 'gpt-4o',
        model_temperature: 0.1,
        model_reasoning: null,
        tool_ids: [],
        output_schema_key: null,
        visibility: 'private',
        project_id: null,
        is_active: true,
        created_at: '2026-02-23T00:00:00Z',
        updated_at: '2026-02-23T00:00:00Z',
      }),
    })

    await createCustomAgent({
      template_source: 'gene',
      name: 'My Agent',
      custom_prompt: 'Prompt',
      model_id: 'gpt-4o',
      allowed_group_ids: ['GROUP_A'],
    })

    expect(mockFetch).toHaveBeenCalledWith(
      '/api/agent-studio/custom-agents',
      expect.objectContaining({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      })
    )
    const fetchOptions = mockFetch.mock.calls[0][1]
    const parsedBody = JSON.parse(fetchOptions.body as string)
    expect(parsedBody.template_source).toBe('gene')
    expect(parsedBody.allowed_group_ids).toEqual(['GROUP_A'])
    expect(parsedBody).not.toHaveProperty('parent_agent_id')
  })

  it('createCustomAgent renders the first structured validation error', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: false,
      json: async () => ({
        detail: {
          artifact_kind: 'custom_agent',
          findings: [
            { severity: 'warning', message: 'Optional warning' },
            { severity: 'error', message: 'Choose an available model.' },
          ],
        },
      }),
    })

    await expect(createCustomAgent({ name: 'Draft' })).rejects.toThrow(
      'Choose an available model.',
    )
  })

  it('cloneAgentToWorkshop posts clone request payload', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        id: '11111111-1111-1111-1111-111111111111',
        agent_id: 'ca_11111111-1111-1111-1111-111111111111',
        user_id: 1,
        template_source: 'gene',
        name: 'Gene Copy',
        description: null,
        custom_prompt: 'Prompt',
        group_prompt_overrides: {},
        icon: '🔧',
        include_group_rules: true,
        model_id: 'gpt-4o',
        model_temperature: 0.1,
        model_reasoning: null,
        tool_ids: [],
        output_schema_key: null,
        visibility: 'private',
        project_id: null,
        is_active: true,
        created_at: '2026-02-23T00:00:00Z',
        updated_at: '2026-02-23T00:00:00Z',
      }),
    })

    await cloneAgentToWorkshop('ca_source', { name: 'Gene Copy', allowed_group_ids: ['GROUP_A'] })

    expect(mockFetch).toHaveBeenCalledWith(
      '/api/agent-studio/agents/ca_source/clone',
      expect.objectContaining({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      })
    )
    const fetchOptions = mockFetch.mock.calls[0][1]
    expect(JSON.parse(fetchOptions.body as string)).toEqual({ name: 'Gene Copy', allowed_group_ids: ['GROUP_A'] })
  })

  it('updateCustomAgent sends allowed_group_ids', async () => {
    mockFetch.mockResolvedValueOnce({ ok: true, json: async () => ({}) })

    await updateCustomAgent('custom-id', { allowed_group_ids: ['GROUP_A'] })

    const fetchOptions = mockFetch.mock.calls[0][1]
    expect(JSON.parse(fetchOptions.body as string)).toEqual({ allowed_group_ids: ['GROUP_A'] })
  })

  it('sends explicit output transitions and the expected executable head', async () => {
    mockFetch.mockResolvedValueOnce({ ok: true, json: async () => ({}) })
    await updateCustomAgent('custom-id', {
      expected_revision_id: 'revision-1', output_contract: { output_state: 'none' },
    })
    expect(JSON.parse(mockFetch.mock.calls[0][1].body)).toEqual({
      expected_revision_id: 'revision-1', output_contract: { output_state: 'none' },
    })
  })

  it('browses exact executable revisions and restores with a head guard', async () => {
    mockFetch.mockResolvedValue({ ok: true, json: async () => ({}) })
    await listAgentExecutionRevisions('custom-id', 5)
    await getAgentExecutionRevision('custom-id', 'revision-2')
    await restoreAgentExecutionRevision('custom-id', 'revision-2', 'revision-7')
    expect(mockFetch.mock.calls[0][0]).toBe('/api/agent-studio/custom-agents/custom-id/execution-revisions?before_revision=5')
    expect(mockFetch.mock.calls[1][0]).toBe('/api/agent-studio/custom-agents/custom-id/execution-revisions/revision-2')
    expect(mockFetch.mock.calls[2][0]).toBe('/api/agent-studio/custom-agents/custom-id/execution-revisions/revision-2/restore')
    expect(JSON.parse(mockFetch.mock.calls[2][1].body)).toEqual({ expected_revision_id: 'revision-7' })
  })

  it('updateCustomAgent falls back safely for malformed structured findings', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: false,
      json: async () => ({ detail: { findings: [{ severity: 'error' }] } }),
    })

    await expect(updateCustomAgent('custom-id', { name: 'Draft' })).rejects.toThrow(
      'Request failed',
    )
  })

  it('setCustomAgentVisibility posts visibility payload', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        id: '11111111-1111-1111-1111-111111111111',
        agent_id: 'ca_11111111-1111-1111-1111-111111111111',
        user_id: 1,
        template_source: 'gene',
        name: 'My Agent',
        description: null,
        custom_prompt: 'Prompt',
        group_prompt_overrides: {},
        icon: '🔧',
        include_group_rules: true,
        model_id: 'gpt-4o',
        model_temperature: 0.1,
        model_reasoning: null,
        tool_ids: [],
        output_schema_key: null,
        visibility: 'project',
        project_id: '11111111-2222-3333-4444-555555555555',
        is_active: true,
        created_at: '2026-02-23T00:00:00Z',
        updated_at: '2026-02-23T00:00:00Z',
      }),
    })

    await setCustomAgentVisibility('ca_11111111-1111-1111-1111-111111111111', 'project')

    expect(mockFetch).toHaveBeenCalledWith(
      '/api/agent-studio/agents/ca_11111111-1111-1111-1111-111111111111/share',
      expect.objectContaining({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      })
    )
    const fetchOptions = mockFetch.mock.calls[0][1]
    expect(JSON.parse(fetchOptions.body as string)).toEqual({ visibility: 'project' })
  })

  it('submitToolIdeaRequest posts idea payload', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        id: 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
        user_id: 1,
        project_id: '11111111-2222-3333-4444-555555555555',
        title: 'Need a new tool',
        description: 'This tool should enrich GO references',
        opus_conversation: [],
        status: 'submitted',
        developer_notes: null,
        resulting_tool_key: null,
        created_at: '2026-02-23T00:00:00Z',
        updated_at: '2026-02-23T00:00:00Z',
      }),
    })

    await submitToolIdeaRequest({
      title: 'Need a new tool',
      description: 'This tool should enrich GO references',
      opus_conversation: [],
    })

    expect(mockFetch).toHaveBeenCalledWith(
      '/api/agent-studio/tool-ideas',
      expect.objectContaining({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      })
    )
    const fetchOptions = mockFetch.mock.calls[0][1]
    expect(JSON.parse(fetchOptions.body as string)).toEqual({
      title: 'Need a new tool',
      description: 'This tool should enrich GO references',
      opus_conversation: [],
    })
  })

  it('listToolIdeaRequests fetches current user requests', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        tool_ideas: [],
        total: 0,
      }),
    })

    await listToolIdeaRequests()

    expect(mockFetch).toHaveBeenCalledWith('/api/agent-studio/tool-ideas')
  })

  it('listFlows uses the shared default page size', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        flows: [],
        total: 0,
        page: 1,
        page_size: 50,
      }),
    })

    await listFlows()

    expect(mockFetch).toHaveBeenCalledWith('/api/flows?page=1&page_size=50', {
      credentials: 'include',
    })
  })

  it('listFlows maps unauthorized responses to the shared login message', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: false,
      status: 401,
    })

    await expect(listFlows()).rejects.toThrow('Please log in to view your flows')
  })

  it('listFlows maps transport failures to a shared connection message', async () => {
    mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'))

    await expect(listFlows()).rejects.toThrow('Failed to connect to server')
  })

  it('listFlows preserves unexpected response parsing errors', async () => {
    const parseError = new SyntaxError('Unexpected token < in JSON at position 0')

    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => {
        throw parseError
      },
    })

    await expect(listFlows()).rejects.toBe(parseError)
  })

  it('createFlow returns the created flow object for immediate UI updates', async () => {
    const createdFlow = {
      id: 'flow-123',
      user_id: 1,
      name: 'Fresh Flow',
      description: 'Saved from builder',
      execution_count: 0,
      last_executed_at: null,
      created_at: '2026-04-03T00:00:00Z',
      updated_at: '2026-04-03T00:00:00Z',
      flow_definition: {
        version: '1.1' as const,
        entry_node_id: 'node_0',
        nodes: [],
        edges: [],
      },
    }

    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => createdFlow,
    })

    const result = await createFlow({
      name: 'Fresh Flow',
      description: 'Saved from builder',
      flow_definition: createdFlow.flow_definition,
    })

    expect(mockFetch).toHaveBeenCalledWith(
      '/api/flows',
      expect.objectContaining({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      })
    )
    expect(result).toEqual(createdFlow)
  })

  it.each(['create', 'update'])('shows canonical findings and repair hints for %s failures', async (operation) => {
    vi.mocked(fetch).mockResolvedValueOnce({ ok: false, status: 422, json: async () => ({ detail: {
      findings: [
        { severity: 'warning', message: 'Advisory warning should be skipped.' },
        { severity: 'error', message: 'The saved checks do not match this revision.', fix_hint: 'Refresh the automatic checks.' },
        { severity: 'error', message: 'Second error should not replace the first.' },
      ],
    } }) } as Response)
    const definition = { version: '1.1' as const, nodes: [], edges: [], entry_node_id: 'input' }
    const request = operation === 'create'
      ? createFlow({ name: 'Test', flow_definition: definition })
      : updateFlow('flow-123', { flow_definition: definition })
    await expect(request).rejects.toThrow('The saved checks do not match this revision. Refresh the automatic checks.')
  })

  it('falls back when flow validation findings contain only non-error or hint-only entries', async () => {
    vi.mocked(fetch).mockResolvedValueOnce({ ok: false, status: 422, json: async () => ({ detail: {
      findings: [
        { severity: 'warning', message: 'Advisory warning.' },
        { severity: 'error', fix_hint: 'Hint without message.' },
      ],
    } }) } as Response)
    const definition = { version: '1.1' as const, nodes: [], edges: [], entry_node_id: 'input' }
    await expect(createFlow({ name: 'Test', flow_definition: definition })).rejects.toThrow('Failed to create flow: 422')
  })

  it('names the field path for request validation errors when selecting a revision', async () => {
    vi.mocked(fetch).mockResolvedValueOnce({ ok: false, status: 422, json: async () => ({ detail: [
      { type: 'extra_forbidden', loc: ['body', 'flow_definition', 'nodes', 1, 'data', 'hasError'], msg: 'Extra inputs are not permitted' },
      { type: 'missing', loc: ['body', 'node_id'], msg: 'Field required' },
      { type: 'value_error', msg: 'No location' },
    ] }) } as Response)
    const definition = { version: '1.1' as const, nodes: [], edges: [], entry_node_id: 'input' }
    await expect(selectFlowRevision(definition, 'node_1', 'revision-new')).rejects.toThrow(
      'flow_definition.nodes[1].data.hasError: Extra inputs are not permitted; node_id: Field required; No location'
    )
  })

  it('keeps plain string details when selecting a revision fails', async () => {
    vi.mocked(fetch).mockResolvedValueOnce({ ok: false, status: 409, json: async () => ({
      detail: 'Review the attached validator before changing revisions.',
    }) } as Response)
    const definition = { version: '1.1' as const, nodes: [], edges: [], entry_node_id: 'input' }
    await expect(selectFlowRevision(definition, 'node_1', 'revision-new')).rejects.toThrow(
      'Review the attached validator before changing revisions.'
    )
  })

  it('updateFlow returns the updated flow object after saving changes', async () => {
    const updatedFlow = {
      id: 'flow-123',
      user_id: 1,
      name: 'Updated Flow',
      description: 'Updated from builder',
      execution_count: 2,
      last_executed_at: null,
      created_at: '2026-04-03T00:00:00Z',
      updated_at: '2026-04-03T01:00:00Z',
      flow_definition: {
        version: '1.1' as const,
        entry_node_id: 'node_0',
        nodes: [],
        edges: [],
      },
    }

    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => updatedFlow,
    })

    const result = await updateFlow('flow-123', {
      name: 'Updated Flow',
      description: 'Updated from builder',
      flow_definition: updatedFlow.flow_definition,
    })

    expect(mockFetch).toHaveBeenCalledWith(
      '/api/flows/flow-123',
      expect.objectContaining({
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
      })
    )
    expect(result).toEqual(updatedFlow)
  })

  it('validates a proposal draft without calling a persistence endpoint', async () => {
    const flowDefinition = {
      version: '1.1' as const,
      entry_node_id: 'node_0',
      nodes: [],
      edges: [],
    }
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ artifact_kind: 'flow', phase: 'post_apply', valid: true, findings: [] }),
    })

    await expect(validateFlowDraft(
      flowDefinition,
      'post_apply',
      `sha256:${'a'.repeat(64)}`,
      `sha256:${'a'.repeat(64)}`,
    )).resolves.toEqual(expect.objectContaining({ valid: true, phase: 'post_apply' }))
    expect(mockFetch).toHaveBeenCalledWith('/api/flows/validate-draft', expect.objectContaining({
      method: 'POST',
      credentials: 'include',
    }))
    expect(mockFetch).not.toHaveBeenCalledWith('/api/flows', expect.anything())
  })

  it('parses the complete provider-neutral Agent Studio SSE contract', async () => {
    const base = { session_id: 'session-1', turn_id: 'turn-1', trace_id: 'trace-1' }
    const events = [
      { ...base, type: 'PROVIDER_CONTEXT_PREFLIGHT', operation: 'agents_sdk_run', payload_summary: { estimated_tokens: 42 } },
      { ...base, type: 'TOOL_SEARCH', status: 'searching' },
      { ...base, type: 'TOOL_SEARCH_RESULT', status: 'loaded', loaded_tool_count: 0 },
      { ...base, type: 'TOOL_USE', tool_name: 'inspect_flow', tool_input: { flow_id: 'flow-1' }, call_id: 'call-1' },
      { ...base, type: 'TOOL_RESULT', tool_name: 'inspect_flow', result: { success: true }, call_id: 'call-1' },
      { ...base, type: 'TEXT_DELTA', delta: 'Checked.' },
      { ...base, type: 'REFUSAL', message: 'The model declined this request.' },
      { ...base, type: 'INCOMPLETE', message: 'The model stopped before completing this turn.' },
      { ...base, type: 'CONTEXT_OVERFLOW', message: 'The conversation exceeded the model context.' },
      { ...base, type: 'ERROR', message: 'The model service had a temporary problem.' },
      { ...base, type: 'DONE' },
    ]
    const body = events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('')
    mockFetch.mockResolvedValueOnce(new Response(body, { status: 200 }))

    const received = []
    for await (const event of streamOpusChat([{ role: 'user', content: 'Inspect this flow' }])) {
      received.push(event)
    }

    expect(received).toEqual(events)
    expect(received.map((event) => event.type)).toEqual([
      'PROVIDER_CONTEXT_PREFLIGHT',
      'TOOL_SEARCH',
      'TOOL_SEARCH_RESULT',
      'TOOL_USE',
      'TOOL_RESULT',
      'TEXT_DELTA',
      'REFUSAL',
      'INCOMPLETE',
      'CONTEXT_OVERFLOW',
      'ERROR',
      'DONE',
    ])
  })

  it('rejects a malformed event before it reaches the UI', () => {
    expect(() => parseAgentStudioChatEvent({ type: 'TEXT_DELTA', delta: 'missing IDs' }))
      .toThrow(AgentStudioStreamProtocolError)
  })
})

describe('Studio stream protocol reporting', () => {
  const session = 'private-chat-session'
  const base = { session_id: session, turn_id: 'private-turn' }
  const partial = { ...base, type: 'TEXT_DELTA', delta: 'private response' }
  const frame = (event: unknown) => 'data: ' + JSON.stringify(event) + '\n\n'
  const messages = [{ role: 'user' as const, content: 'private prompt' }]

  beforeEach(() => {
    mockFetch.mockReset()
    vi.clearAllMocks()
  })

  async function consume(sessionId?: string) {
    const received = []
    for await (const event of streamOpusChat(messages, undefined, sessionId)) received.push(event)
    return received
  }

  it.each([
    { reason: 'malformed_json', body: 'data: {private exception text', sessionId: session, correlated: true },
    { reason: 'invalid_shape', body: frame({ ...base, type: 'TOOL_USE', tool_input: 'private arguments' }), correlated: false },
    { reason: 'unknown_type', body: frame({ ...base, type: 'private event type', result: 'private result' }), correlated: false },
    { reason: 'correlation_mismatch', body: frame(partial) + frame({ ...base, type: 'DONE', turn_id: 'private-other-turn' }), correlated: true },
    { reason: 'missing_terminal', body: frame(partial), correlated: true },
  ])('reports $reason once with only the allowed fields', async ({ reason, body, sessionId, correlated }) => {
    const errorSpy = vi.spyOn(logger, 'error')
    mockFetch.mockResolvedValueOnce(new Response(body)).mockResolvedValueOnce(new Response(null, { status: 204 }))

    await expect(consume(sessionId)).rejects.toMatchObject({
      name: 'AgentStudioStreamProtocolError', reason,
      message: 'AI Chat received an unexpected stream response. Please retry.',
    })
    expect(mockFetch).toHaveBeenCalledTimes(2)
    const [url, init] = mockFetch.mock.calls[1]
    expect(url).toBe('/api/agent-studio/chat/protocol-error')
    expect(init).toMatchObject({ method: 'POST', credentials: 'same-origin', referrerPolicy: 'no-referrer' })
    expect(JSON.parse(init.body)).toEqual(correlated
      ? { reason, session_id_hash: 'sha256:6d1f9522aea16f66' }
      : { reason })
    expect(errorSpy).toHaveBeenCalledOnce()
    expect(JSON.stringify(errorSpy.mock.calls)).not.toContain('private')
    if (reason === 'correlation_mismatch') {
      expect(errorSpy.mock.calls[0][2]?.metadata).toEqual({ reason, eventType: 'DONE' })
    }
  })

  it.each([
    { type: 'DONE' },
    { type: 'REFUSAL', message: 'Declined' },
    { type: 'CONTEXT_OVERFLOW', message: 'Too long' },
    { type: 'INCOMPLETE', message: 'Turn incomplete' },
    { type: 'INCOMPLETE', message: 'Stopped', error_source: 'cancelled' },
    { type: 'ERROR', message: 'Provider failure' },
  ])('yields the terminal $type without a report', async terminal => {
    const event = { ...base, ...terminal }
    mockFetch.mockResolvedValueOnce(new Response(frame(event)))
    expect(await consume()).toEqual([event])
    expect(mockFetch).toHaveBeenCalledTimes(1)
  })

  it('reports a bodyless success once and preserves the original error when reporting fails', async () => {
    mockFetch.mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockRejectedValueOnce(new Error('private reporting failure'))

    await expect(consume(session)).rejects.toMatchObject({ name: 'Error', message: 'No response body' })
    expect(mockFetch).toHaveBeenCalledTimes(2)
    const [url, init] = mockFetch.mock.calls[1]
    expect(url).toBe('/api/agent-studio/chat/protocol-error')
    expect(init).toMatchObject({ method: 'POST', credentials: 'same-origin', referrerPolicy: 'no-referrer' })
    expect(JSON.parse(init.body)).toEqual({ reason: 'missing_terminal', session_id_hash: 'sha256:6d1f9522aea16f66' })
  })

  it('keeps a bodyless HTTP failure out of protocol reporting', async () => {
    mockFetch.mockResolvedValueOnce(new Response(null, { status: 503 }))

    await expect(consume()).rejects.toThrow('Chat request failed: 503')
    expect(mockFetch).toHaveBeenCalledTimes(1)
  })

  it('stays quiet when the consumer closes the iterator', async () => {
    mockFetch.mockResolvedValueOnce(new Response(frame(partial)))
    const stream = streamOpusChat(messages)
    expect((await stream.next()).value).toEqual(partial)
    await stream.return(undefined)
    expect(mockFetch).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['network rejection', () => Promise.reject(new Error('private network failure'))],
    ['HTTP failure', () => Promise.resolve(new Response('private response', { status: 503 }))],
    ['pending report', () => new Promise<Response>(() => {})],
  ] as const)('preserves stream recovery on %s', async (_name, report) => {
    mockFetch.mockResolvedValueOnce(new Response('data: {')).mockImplementationOnce(report)
    await expect(consume()).rejects.toMatchObject({ name: 'AgentStudioStreamProtocolError', reason: 'malformed_json' })
    expect(mockFetch).toHaveBeenCalledTimes(2)
  })
})

describe('flow sharing contracts', () => {
  beforeEach(() => mockFetch.mockReset())

  it('posts visibility and returns viewer metadata', async () => {
    const { shareFlow } = await import('./agentStudioService')
    const shared = { id: 'owned', user_id: 7, is_owner: true, visibility: 'project', project_id: 'project-a', shared_at: '2026-09-09' }
    mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(shared)))
    await expect(shareFlow('owned', 'project')).resolves.toEqual(shared)
    expect(mockFetch).toHaveBeenCalledWith('/api/flows/owned/share', expect.objectContaining({ method: 'POST', body: JSON.stringify({ visibility: 'project' }) }))
  })

  it('clones with an optional name and preserves private owner metadata', async () => {
    const { cloneFlow } = await import('./agentStudioService')
    const copy = { id: 'copy', user_id: 8, is_owner: true, visibility: 'private', project_id: null, shared_at: null, execution_count: 0 }
    mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(copy)))
    await expect(cloneFlow('shared', 'My copy')).resolves.toEqual(copy)
    expect(mockFetch).toHaveBeenCalledWith('/api/flows/shared/clone', expect.objectContaining({ method: 'POST', body: JSON.stringify({ name: 'My copy' }) }))
  })

  it('surfaces authorization and unavailable-agent errors without changing policy', async () => {
    const { cloneFlow, getFlow, shareFlow } = await import('./agentStudioService')
    for (const request of [() => cloneFlow('shared'), () => getFlow('shared'), () => shareFlow('shared', 'private')]) {
      mockFetch.mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'Referenced agent is unavailable to your group' }), { status: 403 }))
      await expect(request()).rejects.toThrow('Referenced agent is unavailable to your group')
    }
  })

  it('includes shared flows on later browse pages', async () => {
    const { listAllFlows } = await import('./agentStudioService')
    mockFetch.mockResolvedValueOnce(new Response(JSON.stringify({ flows: [{ id: 'owned' }], total: 2, page: 1, page_size: 1 })))
    mockFetch.mockResolvedValueOnce(new Response(JSON.stringify({ flows: [{ id: 'shared', is_owner: false }], total: 2, page: 2, page_size: 1 })))
    expect((await listAllFlows()).flows.map((flow) => flow.id)).toEqual(['owned', 'shared'])
    expect(mockFetch).toHaveBeenLastCalledWith('/api/flows?page=2&page_size=1', { credentials: 'include' })
  })
})

describe('shared Workshop contracts', () => {
  beforeEach(() => mockFetch.mockReset())
  it('requests visible scope for discovery while preserving template filtering', async () => {
    const body = { custom_agents: [{ id: 'shared', user_id: 2, visibility: 'project', project_id: 'team' }], total: 1 }
    mockFetch.mockResolvedValueOnce({ ok: true, json: async () => body })
    await expect(listCustomAgents('gene', 'visible')).resolves.toEqual(body)
    expect(mockFetch).toHaveBeenCalledWith('/api/agent-studio/custom-agents?scope=visible&template_source=gene')
  })

  it('preserves owner records and teammate Tool Idea summaries without adding private fields', async () => {
    const summary = { id: 'shared', user_id: 2, project_id: 'team', title: 'Lookup', description: 'Batch lookup', status: 'completed', created_at: '2026-09-09', updated_at: '2026-09-09' }
    const owner = { ...summary, id: 'owned', user_id: 1, opus_conversation: [], developer_notes: null, resulting_tool_key: 'lookup' }
    const body = { tool_ideas: [owner, summary], total: 2 }
    mockFetch.mockResolvedValueOnce({ ok: true, json: async () => body })
    const result = await listToolIdeaRequests()
    expect(result).toEqual(body)
    expect(result.tool_ideas[1]).not.toHaveProperty('opus_conversation')
    expect(result.tool_ideas[1]).not.toHaveProperty('developer_notes')
    expect(result.tool_ideas[1]).not.toHaveProperty('resulting_tool_key')
  })
  it.each([403, 404])('surfaces denied or inaccessible clone responses (%s)', async (status) => {
    mockFetch.mockResolvedValueOnce({ ok: false, status, json: async () => ({ detail: 'Access denied to agent' }) })
    await expect(cloneAgentToWorkshop('ca_inaccessible')).rejects.toThrow('Access denied to agent')
    expect(mockFetch).toHaveBeenCalledTimes(1)
  })

})

 it('gives clone recovery guidance when the server response is not JSON', async () => {
    mockFetch.mockResolvedValueOnce({ ok: false, status: 502, json: async () => { throw new Error('HTML') } })
    await expect(cloneAgentToWorkshop('ca_shared')).rejects.toThrow('Refresh the library and try again')
  })
