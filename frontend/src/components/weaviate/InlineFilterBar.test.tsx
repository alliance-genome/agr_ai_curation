import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '../../test/test-utils';
import InlineFilterBar from './InlineFilterBar';

describe('InlineFilterBar', () => {
  it('renders status tabs, date popover trigger, and search input without vector count filters', () => {
    render(
      <InlineFilterBar
        filters={{}}
        onFilterChange={vi.fn()}
        onClear={vi.fn()}
      />,
    );

    const bar = screen.getByTestId('documents-inline-filter-bar');
    expect(bar).toHaveStyle({ minHeight: '42px' });

    expect(screen.getByRole('tab', { name: 'All' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: 'Ready' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Processing' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Failed' })).toBeInTheDocument();
    const dateButton = screen.getByRole('button', { name: 'Date' });
    expect(dateButton).toHaveAttribute('aria-haspopup', 'dialog');
    expect(dateButton).not.toHaveAttribute('aria-pressed');
    expect(screen.getByRole('textbox', { name: 'Search documents' })).toBeInTheDocument();

    // Engineering vector/chunk count filter is retired from curator filter bar
    expect(screen.queryByRole('button', { name: /Chunks/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/Vector Count/i)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Clear' })).not.toBeInTheDocument();
  });

  it('maps status tabs cleanly to embeddingStatus filter values', () => {
    const onFilterChange = vi.fn();
    render(
      <InlineFilterBar
        filters={{}}
        onFilterChange={onFilterChange}
        onClear={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('tab', { name: 'Ready' }));
    expect(onFilterChange).toHaveBeenLastCalledWith({ embeddingStatus: ['completed'] });

    fireEvent.click(screen.getByRole('tab', { name: 'Processing' }));
    expect(onFilterChange).toHaveBeenLastCalledWith({ embeddingStatus: ['processing', 'pending'] });

    fireEvent.click(screen.getByRole('tab', { name: 'Failed' }));
    expect(onFilterChange).toHaveBeenLastCalledWith({ embeddingStatus: ['failed', 'partial'] });
  });

  it('clears embeddingStatus when switching back to All', () => {
    const onFilterChange = vi.fn();
    render(
      <InlineFilterBar
        filters={{ embeddingStatus: ['completed'] }}
        onFilterChange={onFilterChange}
        onClear={vi.fn()}
      />,
    );

    expect(screen.getByRole('tab', { name: 'Ready' })).toHaveAttribute('aria-selected', 'true');
    fireEvent.click(screen.getByRole('tab', { name: 'All' }));
    expect(onFilterChange).toHaveBeenCalledWith({ embeddingStatus: undefined });
  });

  it('updates and clears the search term and invokes onClear', () => {
    const onFilterChange = vi.fn();
    const onClear = vi.fn();
    const { rerender } = render(
      <InlineFilterBar
        filters={{}}
        onFilterChange={onFilterChange}
        onClear={onClear}
      />,
    );

    fireEvent.change(screen.getByRole('textbox', { name: 'Search documents' }), {
      target: { value: 'PMID:12345' },
    });
    expect(onFilterChange).toHaveBeenCalledWith({ searchTerm: 'PMID:12345' });

    rerender(
      <InlineFilterBar
        filters={{ searchTerm: 'PMID:12345' }}
        onFilterChange={onFilterChange}
        onClear={onClear}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Clear search' }));
    expect(onFilterChange).toHaveBeenLastCalledWith({ searchTerm: undefined });

    fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
    expect(onClear).toHaveBeenCalledTimes(1);
  });

  it('shows active date state and opens the date range popover', () => {
    const onFilterChange = vi.fn();
    const fromDate = new Date('2026-01-10T00:00:00Z');
    render(
      <InlineFilterBar
        filters={{ dateFrom: fromDate }}
        onFilterChange={onFilterChange}
        onClear={vi.fn()}
      />,
    );

    const dateButton = screen.getByRole('button', { name: /From /i });
    expect(dateButton).toHaveAttribute('aria-haspopup', 'dialog');
    expect(dateButton).not.toHaveAttribute('aria-pressed');

    fireEvent.click(dateButton);
    expect(dateButton).toHaveAttribute('aria-expanded', 'true');
    const dialog = screen.getByRole('dialog', { name: 'Filter by date range' });
    expect(dialog).toBeInTheDocument();

    const clearButtons = screen.getAllByRole('button', { name: 'Clear' });
    const popoverClear = clearButtons.find((btn) => dialog.contains(btn));
    expect(popoverClear).toBeDefined();
    fireEvent.click(popoverClear!);
    expect(onFilterChange).toHaveBeenCalledWith({ dateFrom: undefined, dateTo: undefined });
  });

  it('ignores invalid Date objects gracefully when formatting date filter state', () => {
    render(
      <InlineFilterBar
        filters={{ dateFrom: new Date('invalid-date') }}
        onFilterChange={vi.fn()}
        onClear={vi.fn()}
      />,
    );

    expect(screen.getByRole('button', { name: 'Date' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Clear' })).not.toBeInTheDocument();
  });
});
