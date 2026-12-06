import { describe, expect, it } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { ThemeProvider } from '@mui/material/styles';
import { fireEvent, render as rtlRender, screen, within } from '@testing-library/react';
import { createAppTheme, type ThemeMode } from '@/theme';
import WeaviateLayout from './WeaviateLayout';

function renderLayoutAt(initialEntry: string, mode: ThemeMode = 'dark') {
  return rtlRender(
    <ThemeProvider theme={createAppTheme(mode)}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/weaviate/*" element={<WeaviateLayout />}>
            <Route path="documents" element={<div>Library Outlet</div>} />
            <Route path="documents/:id" element={<div>Document Detail Outlet</div>} />
            <Route path="add-literature" element={<div>Add Literature Outlet</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

describe('WeaviateLayout', () => {
  it('renders a 54px top header bar with segmented route switch and no legacy sidebar', () => {
    renderLayoutAt('/weaviate/documents');

    const header = screen.getByTestId('documents-workspace-header');
    expect(header).toHaveStyle({ minHeight: '54px' });
    expect(screen.getByRole('heading', { level: 1, name: 'Documents' })).toBeInTheDocument();

    const nav = screen.getByRole('navigation', { name: 'Documents navigation' });
    const libraryLink = within(nav).getByRole('link', { name: 'Library' });
    const addLink = within(nav).getByRole('link', { name: 'Add Literature' });

    expect(libraryLink).toHaveAttribute('aria-current', 'page');
    expect(libraryLink).toHaveAttribute('href', '/weaviate/documents');
    expect(addLink).not.toHaveAttribute('aria-current');
    expect(addLink).toHaveAttribute('href', '/weaviate/add-literature');

    // Contextual quick CTA on Library route
    expect(screen.getByRole('button', { name: 'Add Literature' })).toBeInTheDocument();
    expect(screen.getByText('Library Outlet')).toBeInTheDocument();

    // Legacy 240px sidebar and stale copyright footer are retired
    expect(screen.queryByText(/2025 AI Curation System/i)).not.toBeInTheDocument();
    expect(document.querySelector('.MuiDrawer-root')).toBeNull();
  });

  it('navigates between Library and Add Literature and updates contextual header slot', () => {
    renderLayoutAt('/weaviate/documents');

    fireEvent.click(screen.getByRole('button', { name: 'Add Literature' }));

    expect(screen.getByText('Add Literature Outlet')).toBeInTheDocument();
    const nav = screen.getByRole('navigation', { name: 'Documents navigation' });
    expect(within(nav).getByRole('link', { name: 'Add Literature' })).toHaveAttribute('aria-current', 'page');
    expect(within(nav).getByRole('link', { name: 'Library' })).not.toHaveAttribute('aria-current');
    expect(screen.queryByRole('button', { name: 'Add Literature' })).not.toBeInTheDocument();
    expect(
      screen.getByText('Paste identifiers or drop PDFs to add papers to your Library'),
    ).toBeInTheDocument();

    fireEvent.click(within(nav).getByRole('link', { name: 'Library' }));
    expect(screen.getByText('Library Outlet')).toBeInTheDocument();
    expect(within(nav).getByRole('link', { name: 'Library' })).toHaveAttribute('aria-current', 'page');
  });

  it('keeps Library active for nested document detail routes', () => {
    renderLayoutAt('/weaviate/documents/doc-123');

    const nav = screen.getByRole('navigation', { name: 'Documents navigation' });
    expect(within(nav).getByRole('link', { name: 'Library' })).toHaveAttribute('aria-current', 'page');
    expect(screen.getByText('Document Detail Outlet')).toBeInTheDocument();
  });

  it('gives routed content a full-width bounded flex frame for nested scroll surfaces', () => {
    renderLayoutAt('/weaviate/documents', 'light');

    const main = document.querySelector('main');
    const outletFrame = screen.getByTestId('weaviate-outlet-frame');

    expect(main).toHaveStyle({
      display: 'flex',
      height: '100%',
      marginLeft: '0px',
      overflow: 'hidden',
    });
    expect(outletFrame).toHaveStyle({
      display: 'flex',
      flexDirection: 'column',
      maxWidth: 'none',
      overflow: 'hidden',
    });
  });
});
