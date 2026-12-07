import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent } from '../../test/test-utils';
import type { ComponentProps } from 'react';
import type DocumentDetailsDialog from '../../components/weaviate/DocumentDetailsDialog';
import DocumentDetail from './DocumentDetail';

const mockNavigate = vi.fn();
const mockParams = { id: 'doc-123' as string | undefined };
let mockSearchParams = new URLSearchParams();

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mockNavigate,
    useParams: () => mockParams,
    useSearchParams: () => [mockSearchParams, vi.fn()] as const,
  };
});

type DialogProps = ComponentProps<typeof DocumentDetailsDialog>;
const originalFetch = global.fetch;

const mockDialog = vi.fn((_props: DialogProps) => <div data-testid="document-details-dialog" />);

vi.mock('../../components/weaviate/DocumentDetailsDialog', () => ({
  __esModule: true,
  default: (props: DialogProps) => mockDialog(props),
}));

const mockFetch = vi.fn();

describe('DocumentDetail page', () => {
  beforeEach(() => {
    mockParams.id = 'doc-123';
    mockSearchParams = new URLSearchParams();
    mockNavigate.mockReset();
    mockDialog.mockReset();
    mockFetch.mockReset();
    mockFetch.mockResolvedValue({
      ok: true,
      json: vi.fn().mockResolvedValue({}),
    });
    global.fetch = mockFetch as unknown as typeof fetch;
  });

  afterEach(() => {
    global.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it('renders the details dialog when an id is present', () => {
    render(<DocumentDetail />);

    expect(screen.getByTestId('document-details-dialog')).toBeInTheDocument();
    expect(mockDialog.mock.lastCall![0].documentId).toBe('doc-123');
    expect(mockDialog.mock.lastCall![0].open).toBe(true);
    expect(mockDialog.mock.lastCall![0].focusSection).toBeNull();
  });

  it('focuses the Files section when section=files query param is present', () => {
    mockSearchParams = new URLSearchParams('section=files');
    render(<DocumentDetail />);

    expect(mockDialog.mock.lastCall![0].focusSection).toBe('files');
  });

  it('navigates back when dialog close handler is triggered', () => {
    render(<DocumentDetail />);

    expect(mockDialog.mock.lastCall![0]).toBeTruthy();
    mockDialog.mock.lastCall![0].onClose();

    expect(mockNavigate).toHaveBeenCalledWith('/weaviate/documents');
  });

  it('calls delete endpoint when delete handler is invoked', async () => {
    render(<DocumentDetail />);

    await mockDialog.mock.lastCall![0].onDelete!('doc-123');

    expect(mockFetch).toHaveBeenCalledWith('/api/weaviate/documents/doc-123', {
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      method: 'DELETE',
    });
  });

  it('calls re-embed endpoint when reembed handler is invoked', async () => {
    render(<DocumentDetail />);

    await mockDialog.mock.lastCall![0].onReembed!('doc-123');

    expect(mockFetch).toHaveBeenCalledWith('/api/weaviate/documents/doc-123/reembed', {
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      method: 'POST',
    });
  });

  it('shows an error message when id is missing', () => {
    mockParams.id = undefined;

    render(<DocumentDetail />);

    expect(screen.getByText(/Missing document identifier/i)).toBeInTheDocument();
    const backButton = screen.getByRole('button', { name: /back to documents/i });
    fireEvent.click(backButton);
    expect(mockNavigate).toHaveBeenCalledWith('/weaviate/documents');
  });
});
