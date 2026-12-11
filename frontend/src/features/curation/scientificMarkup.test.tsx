import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import {
  ScientificMarkupText,
  stripScientificMarkup,
} from './scientificMarkup'

describe('scientificMarkup', () => {
  it('renders allowlisted sup, sub, i, and em tags as real DOM elements', () => {
    const { container } = render(
      <span data-testid="label">
        <ScientificMarkupText text="<i>pax2a</i><sup>tm1</sup> H<sub>2</sub>O <em>in vivo</em>" />
      </span>,
    )

    expect(container.querySelector('i')?.textContent).toBe('pax2a')
    expect(container.querySelector('sup')?.textContent).toBe('tm1')
    expect(container.querySelector('sub')?.textContent).toBe('2')
    expect(container.querySelector('em')?.textContent).toBe('in vivo')
    expect(screen.getByTestId('label').textContent).toBe('pax2atm1 H2O in vivo')
  })

  it('supports nested allowlisted tags and case-insensitive tag names', () => {
    const { container } = render(
      <span data-testid="nested">
        <ScientificMarkupText text="<I>dpp<SUP>hr56</SUP></I>" />
      </span>,
    )

    const italic = container.querySelector('i')
    expect(italic?.textContent).toBe('dpphr56')
    expect(italic?.querySelector('sup')?.textContent).toBe('hr56')
  })

  it('escapes disallowed tags and tags carrying attributes as literal text', () => {
    const { container } = render(
      <span data-testid="xss">
        <ScientificMarkupText text={'<script>alert(1)</script><i onclick="alert(2)">gene</i><img src=x onerror=alert(3)>'} />
      </span>,
    )

    expect(container.querySelector('script')).toBeNull()
    expect(container.querySelector('img')).toBeNull()
    expect(container.querySelector('i')).toBeNull()
    expect(screen.getByTestId('xss').textContent).toBe(
      '<script>alert(1)</script><i onclick="alert(2)">gene</i><img src=x onerror=alert(3)>',
    )
  })

  it('degrades unmatched open/close tags safely to literal text', () => {
    const { container } = render(
      <span data-testid="unmatched">
        <ScientificMarkupText text="a <i>unclosed and </sup> stray" />
      </span>,
    )

    expect(container.querySelector('i')).toBeNull()
    expect(container.querySelector('sup')).toBeNull()
    expect(screen.getByTestId('unmatched').textContent).toBe('a <i>unclosed and </sup> stray')
  })

  it('strips only allowlisted bare tags for plain-text sorting and search', () => {
    expect(stripScientificMarkup('<i>pax2a</i><sup>tm1</sup>')).toBe('pax2atm1')
    expect(stripScientificMarkup('p < 0.05 & <em>n</em> > 10')).toBe('p < 0.05 & n > 10')
    expect(stripScientificMarkup('<script>x</script>')).toBe('<script>x</script>')
  })

  it('keeps stripScientificMarkup strictly identical to rendered text for attributed, unmatched, and crossed tags', () => {
    const cases = [
      '<i onclick="do()">gene</i>',
      'a <i>unclosed and </sup> stray',
      '<i>a<sup>b</i>c</sup>',
      '<sup>outer <sub>inner</sub></sup>',
      'plain text < 5',
    ]

    for (const input of cases) {
      const { container, unmount } = render(
        <span data-testid="parity">
          <ScientificMarkupText text={input} />
        </span>,
      )
      expect(stripScientificMarkup(input)).toBe(container.textContent)
      unmount()
    }
  })
})
