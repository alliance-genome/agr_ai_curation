# Frontend UI/UX Standard

This guide defines the canonical visual, layout, interaction, and accessibility
standards for the AI Curation Platform frontend (`frontend/`). It applies to all
new UI work and any surface touched during maintenance or redesign.

Follow this standard together with
[DEVELOPMENT_DOCTRINE.md](DEVELOPMENT_DOCTRINE.md): prefer replacing legacy
styling and ad-hoc primitives rather than keeping parallel patterns alive.

---

## 1. Single Source of Truth in `frontend/src/theme.ts`

All visual tokens and baseline component defaults live in
`frontend/src/theme.ts`.

| Token | Dark (default) | Light | Source |
|---|---|---|---|
| UI font | `"Geist", "Inter", "Roboto", "Helvetica", "Arial", sans-serif` | Same | `theme.typography.fontFamily` |
| Monospace font | `"Geist Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace` | Same | `MONO_FONT_FAMILY` / `theme.typography.monoFontFamily` |
| Numeric figures | `font-variant-numeric: tabular-nums` | Same | `MuiCssBaseline` `body` |
| Page canvas | `#0f1217` | `#f6f9fc` | `theme.palette.background.default` |
| Elevated surface | `#1b212b` | `#ffffff` | `theme.palette.background.paper` |
| Primary accent | `#3b82f6` | `#1565c0` | `theme.palette.primary.main` |
| Top AppBar | `#1c5fb8` (`#ffffff` text) | `#1c5fb8` (`#ffffff` text) | `MuiAppBar` |
| Elevation shadow | `0 4px 24px rgba(2, 8, 20, 0.5)` | `0 4px 20px rgba(15, 23, 42, 0.08)` | Mode-aware `tintedShadow` in `theme.ts` |

### Rules

- **Zero bare hex or `rgba()` values outside `theme.ts`.** Derive surface,
  border, text, and state tints from `theme.palette.*` and `alpha()`.
- **Zero raw HTML `<button>` elements or legacy global CSS (`App.css`) in app
  chrome.** Use MUI components (`Button`, `IconButton`, `ButtonBase`, `Alert`,
  `Tooltip`, `Menu`, `Popover`) styled via `theme.ts` and `sx`.
- **Use theme `rem` typography and spacing units** (`0.6875rem`, `0.75rem`,
  `0.8125rem`, `0.875rem`, `px: 1.5`) instead of raw pixel font/padding strings
  like `'13px'` or `'11px'`.
- **Reuse shared primitives** instead of copy-pasting styles. Use
  `tactileButtonSx` / `tactileIconButtonSx` from
  `frontend/src/components/common/buttonStyles.ts` for secondary outlined toolbar
  and header controls.
- **Do not override `body` font-family in `index.css`.** `MuiCssBaseline` owns
  the document font stack.

---

## 2. Strict 3-Role Chip, Badge & Metadata Taxonomy

Never make static status badges look clickable, and never make interactive
chips look flat. Every compact indicator belongs to exactly one of three roles:

| Role | Purpose | Visual Spec | Interaction | Examples |
|---|---|---|---|---|
| **1. Metadata** | High-frequency contextual values | Plain borderless text separated by `·`, optional `6px` circular status dot. Never boxed in a chip. | Non-interactive | `PMID:123456 · Gene · In Progress`, `p. 5 / 12`, `3 / 5 reviewed` |
| **2. Status / Category Pill** | Static state or classification | `999px` pill radius, `22px` height (up to `26px` when paired with an icon + receipt ID), soft alpha tint (`0.12–0.16` dark / `0.08–0.12` light) + `1px` `alpha(color, 0.30)` border, `fontWeight: 500`, `cursor: default`. | Strictly non-clickable (optional hover tooltip for detail) | `Submitted`, `Has data (Positive)`, `Exact quote · p.5` |
| **3. Interactive Chip / Picker** | Clickable filter, selector, or evidence jump | `6px` radius, `24px` height, subtle `1px` border, trailing chevron/icon when appropriate, unmistakable `:hover`, `:focus-visible`, and `aria-pressed` / `aria-expanded` states. | Clickable (`<button>` / `ButtonBase` / clickable `Chip`) | `Reading: Main paper ▾`, queue filter toggles, clickable evidence anchors |

---

## 3. Pane Header, Navigation & Vertical Chrome Budget

Adjacent workspace panes must align horizontally and keep chrome compact so
curators spend screen height on papers, chat, and review tables.

- **Top AppBar:** Fixed deep-blue bar (`#1c5fb8`). Every internal route link
  MUST render an explicit active-route indicator: `aria-current="page"`,
  subtle translucent highlight (`alpha(common.white, 0.16)`), a `2px` bottom
  white bar, and a high-contrast white `:focus-visible` outline.
- **Primary pane header baseline:** `44px` minimum height across adjacent panes
  (e.g., PDF viewer header aligned with chat/work-pane headers).
- **Page header & filter subbar:** `54px` primary page/workspace header, `42px`
  filter/action subbar.
- **PDF Viewer chrome budget:** Maximum **2 rows / `80px` total height**
  including the compact page/zoom/search toolbar. Never stack duplicate titles
  or prose lines explaining an adjacent status pill.
- **Two tab-bar tiers only:**
  - **Primary tabs:** `40px` height.
  - **Compact / sub-tabs:** `36px` height.
  - **Active indicator:** `2px` height everywhere (enforced by `MuiTabs` in
    `theme.ts`).

---

## 4. Single-Primary-CTA Button Hierarchy

Every pane or toolbar should make the primary action unmistakable at a glance:

- **At most 1 filled (`variant="contained"`) primary CTA** per pane or toolbar.
- **Secondary controls** use quiet `outlined` tactile controls
  (`tactileButtonSx`) or `IconButton` controls (`tactileIconButtonSx`).
- **Destructive actions** (`Reset Chat`, `Delete`, `Remove`) stay quiet ghost or
  icon controls that tint `error.main` only on hover; reserve solid filled
  `color="error"` buttons for confirmation dialogs.
- **Sentence case everywhere.** `MuiButton` and `MuiTab` default to
  `textTransform: 'none'` in `theme.ts` — never render `ALL CAPS` button labels.
- **Standard button sizing (from `theme.ts`):**
  - `size="small"`: `minHeight: 30px`, `fontSize: 0.8125rem`, `borderRadius: 6px`.
  - `size="medium"`: `minHeight: 36px`, `fontSize: 0.875rem`, `borderRadius: 6px`.

---

## 5. Zero Double-Disclosure Popups

Never hide common actions behind nested overflow menus (such as a floating `⋯`
pill that opens a bar containing a second `⋮` menu).

- **Assistant turn actions:** Use a quiet `24px` inline turn footer with icons
  and concise labels: `Copy · Feedback · Agent Studio · Debug ID`.
- **Keyboard and touch parity:** Keep the latest assistant turn's action footer
  clearly visible. Older turns may sit gently muted and reveal on both `:hover`
  and `:focus-within` — never hide controls exclusively behind hover.
- **Instant copy feedback:** Clicking `Copy` or `Debug ID` swaps the label/icon
  to `✓ Copied!` for `1.5–2s` and announces the confirmation via an
  `aria-live="polite"` region.

---

## 6. Unified Notice & Banner Strip

Use one consistent MUI `<Alert>` / compact notice-strip pattern (following
`WorkspaceNoticeStrip`) for warnings, errors, and transient runtime status:

- **Auto-hidden when healthy.** Render nothing when there are no active notices
  — never keep permanent instructional or reminder boxes occupying vertical
  space.
- **One mechanism per workspace.** Do not mix custom CSS warning banners,
  inline colored `<div>` bars, and MUI `<Alert>` components in the same view.

---

## 7. Intentional Hit-Target & Icon-Size Tiers

Keep interactive density intentional without creating tiny, hard-to-click
targets:

| Context | Minimum Hit Target | Notes |
|---|---|---|
| Standard desktop controls | `28–36px` (`30px` small / `36px` medium) | Header buttons, toolbar actions, nav links. Never `20×20px` header controls. |
| Touch / coarse pointer (`@media (hover: none)`) | `44×44px` | Expand tap area on touch devices. |
| Dense data-grid cell overlays only | `24×24px` minimum | Must pair with a keyboard shortcut or Inspector drawer fallback. |

### Icon Size Scale

Use only three standard icon sizes:

- **`16px` (`1rem`):** Compact inline controls, small chips, dense table actions.
- **`18px` (`1.125rem`):** Standard buttons, toolbar actions, tabs.
- **`20px` (`1.25rem`):** Top AppBar navigation icons and primary section emphasis.

### Keyboard Focus

Every interactive element must render an unmistakable keyboard focus ring:
`2px solid` `theme.palette.primary.main` with `2px` offset (or `-2px` inset
inside flush tab bars) via `:focus-visible`. On the deep-blue `#1c5fb8` AppBar,
use `2px solid` `theme.palette.common.white`.

---

## 8. Dark + Light Parity & Curator-Plain Copy

- **Verify both modes.** Dark mode is the default, and light mode is a
  first-class theme. Never hardcode `common.white` for body/heading text on
  cards or panels that render on light surfaces; use `text.primary`,
  `text.secondary`, and mode-aware `palette[tone].light` / `palette[tone].dark`.
- **No duplicate chrome copy.** Do not repeat an adjacent pane's title or write
  a sentence that merely restates a nearby status pill.
- **Progressive disclosure for diagnostics.** Keep curator-facing actions
  visible and tuck engineering metadata (`Session ID`, run IDs, memory counts,
  sync mode details) behind a 1-click `ⓘ` popover or tooltip.
- **Curator-plain language.** Translate internal states into plain scientific
  or workflow terms. Never expose double-negative raw API booleans (such as
  `Negated = False`); write `Has data (Positive)` / `No data (Negative)`
  instead.
- **Never rely on color alone.** Pair every semantic color with unambiguous
  text or an icon (WCAG 1.4.1).

---

## Pre-PR UI Review Checklist

Before opening a frontend PR, verify:

- [ ] No bare hex or `rgba()` colors introduced outside `frontend/src/theme.ts`.
- [ ] No raw HTML `<button>` or new legacy global CSS rules in app chrome.
- [ ] Chips, pills, and metadata follow the 3-role taxonomy (no boxed metadata,
      no clickable-looking static pills).
- [ ] At most one filled primary CTA per pane/toolbar; sentence-case labels.
- [ ] Pane headers respect the `44px` / `54px` / `80px` chrome budget and `2px`
      tab indicators.
- [ ] All interactive controls meet hit-target minimums and have visible
      `:focus-visible` outlines.
- [ ] Tested in both **dark** and **light** themes with readable contrast.
- [ ] Copy is curator-plain, non-duplicative, and pairs color with text.
