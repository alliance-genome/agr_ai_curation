// @vitest-environment jsdom
import { chipClasses } from '@mui/material/Chip';
import { ThemeProvider } from '@mui/material/styles';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { createTraceReviewTheme } from '../theme/theme';
import { TraceSummaryData } from '../types';
import { TraceSummaryView } from './TraceSummaryView';

const summary: TraceSummaryData = {
  trace_info: {
    trace_id: 'trace-groups',
    name: 'Group context trace',
    timestamp: '2026-09-13T00:00:00Z',
    tags: [],
    bookmarked: false,
  },
  query: 'Summarize the document.',
  timing: {
    total_latency_seconds: 0,
    created_at: '2026-09-13T00:00:00Z',
    updated_at: '2026-09-13T00:00:00Z',
  },
  cost: { total_cost: 0, currency: 'USD' },
  generation_stats: {
    total_generations: 0,
    total_prompt_tokens: 0,
    total_completion_tokens: 0,
    total_tokens: 0,
    models_used: {},
  },
  tool_summary: { total_tool_calls: 0, tool_counts: {}, unique_tools: [] },
  errors: [],
  has_errors: false,
  context_overflow_detected: false,
  agent_info: {},
  links: {},
};

afterEach(cleanup);

describe('TraceSummaryView group context', () => {
  it.each([
    { groups: ['group-alpha'], countLabel: '1 Group Active' },
    { groups: ['group-alpha', 'FB'], countLabel: '2 Groups Active' },
  ])('renders opaque group chips with $countLabel', ({ groups, countLabel }) => {
    const { container } = render(
      <TraceSummaryView data={{
        ...summary,
        group_context: {
          active_groups: groups,
          injection_active: true,
          group_count: groups.length,
        },
      }} />,
    );

    expect(screen.getByText('Group Context')).toBeDefined();
    expect(screen.getByText(countLabel)).toBeDefined();
    const outlinedChips = container.querySelectorAll(`.${chipClasses.outlined}`);
    expect(Array.from(outlinedChips, (chip) => chip.textContent)).toEqual(groups);
  });

  it('hides group context when injection is inactive', () => {
    render(
      <TraceSummaryView data={{
        ...summary,
        group_context: {
          active_groups: ['group-alpha'],
          injection_active: false,
          group_count: 1,
        },
      }} />,
    );

    expect(screen.queryByText('Group Context')).toBeNull();
    expect(screen.queryByText('group-alpha')).toBeNull();
    expect(screen.queryByText('1 Group Active')).toBeNull();
  });

  it('hides group context when the optional context is absent', () => {
    render(<TraceSummaryView data={summary} />);

    expect(screen.queryByText('Group Context')).toBeNull();
  });
});

it.each(['light', 'dark'] as const)('uses the %s palette for cost and caption text', (mode) => {
  const theme = createTraceReviewTheme(mode);
  render(<ThemeProvider theme={theme}><TraceSummaryView data={summary} /></ThemeProvider>);

  expect(getComputedStyle(screen.getByText('Query')).color).toBe(
    mode === 'dark' ? 'rgb(176, 176, 176)' : 'rgb(81, 96, 111)',
  );
  expect(getComputedStyle(screen.getByText('$0.000000')).color).toBe(
    mode === 'dark' ? 'rgb(102, 187, 106)' : 'rgb(46, 125, 50)',
  );
});
