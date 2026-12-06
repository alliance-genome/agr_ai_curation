// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import { DocumentHierarchyView } from './DocumentHierarchyView';

afterEach(cleanup);

it('keeps the section name and counts inside a single accordion heading', () => {
  render(<DocumentHierarchyView data={{
    found: true,
    document_name: 'Example',
    structure_type: 'hierarchy',
    top_level_sections: ['Results'],
    sections: [{ name: 'Results', page_range: '2–3', chunk_count: 2, subsections: [] }],
    raw_hierarchy_text: null,
    chunk_count_total: 2,
  }} />);

  const toggle = screen.getByRole('button', { name: 'Results p.2–3 2 chunks' });
  expect(toggle.closest('h3')).not.toBeNull();
  expect(toggle.querySelector('h1,h2,h3,h4,h5,h6,p,div')).toBeNull();
  expect(toggle.getAttribute('aria-expanded')).toBe('true');
  fireEvent.click(toggle);
  expect(toggle.getAttribute('aria-expanded')).toBe('false');
});
