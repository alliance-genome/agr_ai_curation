// @vitest-environment jsdom
import { gridClasses } from '@mui/material/Grid';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { TokenAnalysisData } from '../types';
import { TokenAnalysisView } from './TokenAnalysisView';

const providerUsageOnly: TokenAnalysisData = {
  found: true,
  total_cost: 0,
  total_latency: 0,
  total_generations: 0,
  total_prompt_tokens: 0,
  total_completion_tokens: 0,
  generations: [],
  context_growth: [],
  model_breakdown: {},
  provider_usage: [
    {
      requested_provider: 'openrouter',
      requested_model: 'deepseek/deepseek-v4-pro-0813',
      actual_provider: null,
      actual_model: null,
      routing_attempt: 1,
      latency_ms: 1234,
      input_tokens: 10,
      output_tokens: 20,
      total_tokens: 30,
      billed_cost: {
        amount: '0.0012300',
        unit: 'credits',
        source: 'openrouter_usage',
      },
    },
  ],
  context_overflow_detected: false,
};

afterEach(cleanup);

describe('TokenAnalysisView provider usage', () => {
  it('renders a provider-usage-only payload without inventing an actual route', () => {
    render(<TokenAnalysisView data={providerUsageOnly} />);

    expect(screen.getByText('Provider Usage')).toBeDefined();
    for (const value of ['openrouter / deepseek/deepseek-v4-pro-0813', 'Absent', '0.0012300 credits', 'openrouter_usage']) {
      expect(screen.getByText(value, { selector: 'td' })).toBeDefined();
    }
  });

  it('sizes all four summary cards for one, two, and four columns across breakpoints', () => {
    render(<TokenAnalysisView data={providerUsageOnly} />);

    for (const label of ['Total Cost', 'Total Latency', 'Prompt Tokens', 'Completion Tokens']) {
      const cell = screen.getByText(label, { selector: 'p' }).closest(`.${gridClasses.root}`);
      expect(Array.from(cell?.classList ?? [])).toEqual(expect.arrayContaining([
        'MuiGrid-grid-xs-12', 'MuiGrid-grid-sm-6', 'MuiGrid-grid-md-3',
      ]));
    }
  });

  it('preserves the no-token-data panel when provider usage is absent', () => {
    render(
      <TokenAnalysisView data={{ ...providerUsageOnly, found: false, provider_usage: [] }} />,
    );

    expect(screen.getByText('No token data found in this trace')).toBeDefined();
  });
});
