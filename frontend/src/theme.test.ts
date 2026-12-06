import { describe, it, expect } from 'vitest'
import { createAppTheme, MONO_FONT_FAMILY } from './theme'

describe('app theme (dark)', () => {
  const t = createAppTheme('dark')
  it('uses the Geist font stack', () => {
    expect(t.typography.fontFamily).toMatch(/^"Geist"/)
  })
  it('exposes the Geist Mono typography token', () => {
    expect(MONO_FONT_FAMILY).toMatch(/^"Geist Mono"/)
    expect(t.typography.monoFontFamily).toBe(MONO_FONT_FAMILY)
  })
  it('uses the vivid (not neon, not washed-out) blue accent', () => {
    expect(t.palette.primary.main.toLowerCase()).toBe('#3b82f6')
  })
  it('keeps layered surfaces with real contrast', () => {
    expect(t.palette.background.default.toLowerCase()).toBe('#0f1217')
    expect(t.palette.background.paper.toLowerCase()).toBe('#1b212b')
    expect(t.palette.background.default).not.toBe(t.palette.background.paper)
  })
  it('renders a colored AppBar with high-contrast white focus-visible rings', () => {
    const appBar = (t.components?.MuiAppBar?.styleOverrides?.root ?? {}) as Record<string, unknown>
    expect(String(appBar.backgroundColor).toLowerCase()).toBe('#1c5fb8')
    const focusRule = appBar['& a:focus-visible, & button:focus-visible, & [role="button"]:focus-visible'] as
      | Record<string, unknown>
      | undefined
    expect(focusRule?.outline).toBe('2px solid #ffffff')
  })
  it('enables tabular figures on the body', () => {
    const body = (t.components?.MuiCssBaseline?.styleOverrides as { body?: Record<string, unknown> } | undefined)?.body ?? {}
    expect(body.fontVariantNumeric).toBe('tabular-nums')
  })
  it('defines canonical MuiButton, MuiIconButton, MuiChip, MuiTabs, MuiTab, and MuiTooltip defaults', () => {
    const buttonRoot = (t.components?.MuiButton?.styleOverrides?.root ?? {}) as Record<string, unknown>
    const buttonSmall = (t.components?.MuiButton?.styleOverrides?.sizeSmall ?? {}) as Record<string, unknown>
    expect(buttonRoot.textTransform).toBe('none')
    expect(buttonRoot.borderRadius).toBe(6)
    expect(buttonRoot.fontWeight).toBe(500)
    expect(buttonRoot['&:focus-visible']).toBeTruthy()
    expect(buttonSmall.minHeight).toBe(30)
    expect(buttonSmall.fontSize).toBe('0.8125rem')

    const iconButtonRoot = (t.components?.MuiIconButton?.styleOverrides?.root ?? {}) as Record<string, unknown>
    expect(iconButtonRoot.borderRadius).toBe(6)
    expect(iconButtonRoot['&:focus-visible']).toBeTruthy()

    const chipRoot = (t.components?.MuiChip?.styleOverrides?.root ?? {}) as Record<string, unknown>
    const chipSmall = (t.components?.MuiChip?.styleOverrides?.sizeSmall ?? {}) as Record<string, unknown>
    expect(chipRoot.fontWeight).toBe(500)
    expect(chipSmall.height).toBe(24)
    expect(chipSmall.fontSize).toBe('0.75rem')

    const tabsIndicator = (t.components?.MuiTabs?.styleOverrides?.indicator ?? {}) as Record<string, unknown>
    expect(tabsIndicator.height).toBe(2)

    const tabRoot = (t.components?.MuiTab?.styleOverrides?.root ?? {}) as Record<string, unknown>
    expect(tabRoot.textTransform).toBe('none')
    expect(tabRoot.fontWeight).toBe(500)

    const tooltip = (t.components?.MuiTooltip?.styleOverrides?.tooltip ?? {}) as Record<string, unknown>
    expect(tooltip.fontSize).toBe('0.75rem')
  })
})

describe('app theme (light vs dark parity)', () => {
  const dark = createAppTheme('dark')
  const light = createAppTheme('light')

  it('uses mode-aware elevation shadows instead of dark shadows in light mode', () => {
    const darkCard = (dark.components?.MuiCard?.styleOverrides?.root ?? {}) as Record<string, unknown>
    const lightCard = (light.components?.MuiCard?.styleOverrides?.root ?? {}) as Record<string, unknown>

    expect(darkCard.boxShadow).toBe('0 4px 24px rgba(2, 8, 20, 0.5)')
    expect(lightCard.boxShadow).toBe('0 4px 20px rgba(15, 23, 42, 0.08)')
    expect(lightCard.boxShadow).not.toBe(darkCard.boxShadow)
  })

  it('provides light-mode surfaces, monospace token, and sentence-case button defaults', () => {
    expect(light.palette.mode).toBe('light')
    expect(light.palette.background.default.toLowerCase()).toBe('#f6f9fc')
    expect(light.palette.background.paper.toLowerCase()).toBe('#ffffff')
    expect(light.typography.monoFontFamily).toBe(MONO_FONT_FAMILY)

    const buttonRoot = (light.components?.MuiButton?.styleOverrides?.root ?? {}) as Record<string, unknown>
    expect(buttonRoot.textTransform).toBe('none')
  })
})
