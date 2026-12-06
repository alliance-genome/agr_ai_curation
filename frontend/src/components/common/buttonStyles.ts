import { alpha, type SxProps, type Theme } from '@mui/material/styles'

/**
 * Shared secondary outlined button style for pane headers and toolbars.
 * Provides crisp surface/border contrast in both dark and light modes.
 */
export function getTactileButtonSx(theme: Theme) {
  return {
    height: 30,
    minHeight: 30,
    px: 1.25,
    borderRadius: '6px',
    borderColor: theme.palette.divider,
    backgroundColor: theme.palette.mode === 'dark'
      ? alpha(theme.palette.common.white, 0.05)
      : theme.palette.background.paper,
    color: theme.palette.text.primary,
    boxShadow: theme.palette.mode === 'dark'
      ? `0 1px 2px ${alpha(theme.palette.common.black, 0.35)}`
      : `0 1px 2px ${alpha(theme.palette.text.primary, 0.08)}`,
    fontSize: '0.75rem',
    fontWeight: 500,
    letterSpacing: 0,
    minWidth: 0,
    textTransform: 'none' as const,
    whiteSpace: 'nowrap' as const,
    '&:hover': {
      backgroundColor: theme.palette.action.hover,
      borderColor: alpha(theme.palette.primary.main, 0.45),
    },
  }
}

export const tactileButtonSx: SxProps<Theme> = (theme) => getTactileButtonSx(theme)

/**
 * Shared 30x30px square tactile IconButton style for pane headers and toolbars.
 */
export function getTactileIconButtonSx(theme: Theme) {
  return {
    ...getTactileButtonSx(theme),
    width: 30,
    px: 0,
    flexShrink: 0,
    border: `1px solid ${theme.palette.divider}`,
  }
}

export const tactileIconButtonSx: SxProps<Theme> = (theme) => getTactileIconButtonSx(theme)

/**
 * Returns true when the current pathname belongs to a top AppBar route.
 */
export function isAppBarRouteActive(pathname: string, routePath: string): boolean {
  const normalizedPath = pathname.replace(/\/+$/, '') || '/'
  const normalizedTarget = routePath.replace(/\/+$/, '') || '/'

  if (normalizedTarget === '/') {
    return normalizedPath === '/'
  }

  return normalizedPath === normalizedTarget || normalizedPath.startsWith(`${normalizedTarget}/`)
}

/**
 * Shared top AppBar navigation item styles with an explicit active-route indicator
 * (subtle translucent pill + 2px bottom highlight bar) and high-contrast focus ring.
 */
export function getAppBarNavItemSx(isActive: boolean): SxProps<Theme> {
  return (theme) => ({
    position: 'relative',
    display: 'flex',
    alignItems: 'center',
    gap: 0.5,
    px: 1,
    py: 0.5,
    minHeight: 34,
    borderRadius: '6px',
    cursor: 'pointer',
    textDecoration: 'none',
    color: 'inherit',
    marginRight: 1,
    backgroundColor: isActive ? alpha(theme.palette.common.white, 0.16) : 'transparent',
    opacity: isActive ? 1 : 0.9,
    transition: 'background-color 150ms ease, opacity 150ms ease',
    '& .MuiTypography-root': {
      fontWeight: isActive ? 600 : 400,
    },
    '&::after': isActive
      ? {
          content: '""',
          position: 'absolute',
          left: 8,
          right: 8,
          bottom: 0,
          height: 2,
          borderRadius: '2px 2px 0 0',
          backgroundColor: theme.palette.common.white,
        }
      : undefined,
    '&:hover': {
      backgroundColor: alpha(theme.palette.common.white, isActive ? 0.2 : 0.1),
      opacity: 1,
    },
    '&:focus-visible': {
      outline: `2px solid ${theme.palette.common.white}`,
      outlineOffset: 2,
    },
  })
}
