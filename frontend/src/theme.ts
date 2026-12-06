import { alpha, createTheme } from '@mui/material/styles';
import type { PaletteMode } from '@mui/material';
import type { ThemeOptions } from '@mui/material/styles';

export type ThemeMode = PaletteMode;

export const DEFAULT_THEME_MODE: ThemeMode = 'dark';

export const MONO_FONT_FAMILY =
  '"Geist Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';

declare module '@mui/material/styles' {
  interface TypographyVariants {
    monoFontFamily: string;
  }

  interface TypographyVariantsOptions {
    monoFontFamily?: string;
  }
}

const darkPrimary = {
  main: '#3b82f6',
  light: '#60a5fa',
  dark: '#2563eb',
  contrastText: '#ffffff',
};

const lightPrimary = {
  main: '#1565c0',
  light: '#42a5f5',
  dark: '#0d47a1',
  contrastText: '#ffffff',
};

const secondary = {
  main: '#1565c0',
  light: '#42a5f5',
  dark: '#0d47a1',
  contrastText: '#ffffff',
};

function getModeTokens(mode: ThemeMode) {
  const primary = mode === 'light' ? lightPrimary : darkPrimary;

  if (mode === 'light') {
    return {
      primary,
      backgroundDefault: '#f6f9fc',
      backgroundPaper: '#ffffff',
      textPrimary: '#102033',
      textSecondary: 'rgba(16, 32, 51, 0.68)',
      divider: 'rgba(16, 32, 51, 0.12)',
      actionActive: 'rgba(16, 32, 51, 0.56)',
      actionHover: alpha(primary.main, 0.08),
      actionSelected: alpha(primary.main, 0.14),
      actionDisabled: 'rgba(16, 32, 51, 0.3)',
      actionDisabledBackground: 'rgba(16, 32, 51, 0.1)',
    };
  }

  return {
    primary,
    backgroundDefault: '#0f1217',
    backgroundPaper: '#1b212b',
    textPrimary: '#ffffff',
    textSecondary: 'rgba(255, 255, 255, 0.7)',
    divider: 'rgba(255, 255, 255, 0.16)',
    actionActive: 'rgba(255, 255, 255, 0.54)',
    actionHover: 'rgba(255, 255, 255, 0.08)',
    actionSelected: 'rgba(255, 255, 255, 0.16)',
    actionDisabled: 'rgba(255, 255, 255, 0.3)',
    actionDisabledBackground: 'rgba(255, 255, 255, 0.12)',
  };
}

function buildThemeOptions(mode: ThemeMode): ThemeOptions {
  const tokens = getModeTokens(mode);

  // Mode-aware elevation shadow (crisp slate tint on light, deep navy tint on dark)
  const tintedShadow = mode === 'light'
    ? '0 4px 20px rgba(15, 23, 42, 0.08)'
    : '0 4px 24px rgba(2, 8, 20, 0.5)';

  const focusVisibleStyle = {
    outline: `2px solid ${tokens.primary.main}`,
    outlineOffset: 2,
  };

  return {
    palette: {
      mode,
      primary: tokens.primary,
      secondary,
      background: {
        default: tokens.backgroundDefault,
        paper: tokens.backgroundPaper,
      },
      text: {
        primary: tokens.textPrimary,
        secondary: tokens.textSecondary,
      },
      divider: tokens.divider,
      action: {
        active: tokens.actionActive,
        hover: tokens.actionHover,
        selected: tokens.actionSelected,
        disabled: tokens.actionDisabled,
        disabledBackground: tokens.actionDisabledBackground,
      },
    },
    typography: {
      fontFamily: '"Geist", "Inter", "Roboto", "Helvetica", "Arial", sans-serif',
      monoFontFamily: MONO_FONT_FAMILY,
      fontWeightMedium: 500,
      h1: {
        fontSize: '1.5rem',
        fontWeight: 500,
        color: tokens.textPrimary,
      },
      h6: {
        fontSize: '1.25rem',
        fontWeight: 500,
      },
    },
    components: {
      MuiCssBaseline: {
        styleOverrides: {
          body: {
            fontVariantNumeric: 'tabular-nums',
          },
          'code, pre, kbd': {
            fontFamily: MONO_FONT_FAMILY,
          },
        },
      },
      MuiButton: {
        styleOverrides: {
          root: {
            textTransform: 'none',
            borderRadius: 6,
            fontWeight: 500,
            '&:focus-visible': focusVisibleStyle,
          },
          sizeSmall: {
            minHeight: 30,
            fontSize: '0.8125rem',
          },
          sizeMedium: {
            minHeight: 36,
            fontSize: '0.875rem',
          },
        },
      },
      MuiIconButton: {
        styleOverrides: {
          root: {
            borderRadius: 6,
            '&:focus-visible': focusVisibleStyle,
          },
        },
      },
      MuiChip: {
        styleOverrides: {
          root: {
            fontWeight: 500,
          },
          sizeSmall: {
            height: 24,
            fontSize: '0.75rem',
          },
        },
      },
      MuiTabs: {
        styleOverrides: {
          indicator: {
            height: 2,
          },
        },
      },
      MuiTab: {
        styleOverrides: {
          root: {
            textTransform: 'none',
            fontWeight: 500,
            '&:focus-visible': {
              ...focusVisibleStyle,
              outlineOffset: -2,
            },
          },
        },
      },
      MuiTooltip: {
        styleOverrides: {
          tooltip: {
            backgroundColor: mode === 'dark' ? '#0b0e14' : '#102033',
            color: '#ffffff',
            border: mode === 'dark'
              ? `1px solid ${tokens.divider}`
              : '1px solid rgba(16, 32, 51, 0.16)',
            fontSize: '0.75rem',
            fontWeight: 400,
            lineHeight: 1.4,
            padding: '6px 10px',
            borderRadius: 6,
            boxShadow: tintedShadow,
          },
          arrow: {
            color: mode === 'dark' ? '#0b0e14' : '#102033',
          },
        },
      },
      MuiDrawer: {
        styleOverrides: {
          paper: {
            backgroundColor: tokens.backgroundPaper,
            borderRight: `1px solid ${tokens.divider}`,
            boxShadow: tintedShadow,
          },
        },
      },
      MuiDialog: {
        styleOverrides: {
          paper: {
            boxShadow: tintedShadow,
          },
        },
      },
      MuiMenu: {
        styleOverrides: {
          paper: {
            boxShadow: tintedShadow,
          },
        },
      },
      MuiCard: {
        styleOverrides: {
          root: {
            boxShadow: tintedShadow,
          },
        },
      },
      MuiAppBar: {
        defaultProps: {
          elevation: 0,
        },
        styleOverrides: {
          root: {
            backgroundColor: '#1c5fb8', // confident deep blue nav bar
            color: '#ffffff',
            borderBottom: '1px solid rgba(255, 255, 255, 0.16)',
            backgroundImage: 'none',
            boxShadow: 'none',
            zIndex: 1201, // Above drawer
            '& a:focus-visible, & button:focus-visible, & [role="button"]:focus-visible': {
              outline: '2px solid #ffffff',
              outlineOffset: 2,
            },
          },
        },
      },
      MuiListItemButton: {
        styleOverrides: {
          root: {
            '&:hover': {
              backgroundColor: tokens.actionHover,
            },
            '&.Mui-selected': {
              backgroundColor: alpha(tokens.primary.main, mode === 'dark' ? 0.16 : 0.14),
              '&:hover': {
                backgroundColor: alpha(tokens.primary.main, mode === 'dark' ? 0.24 : 0.2),
              },
            },
          },
        },
      },
      MuiPaper: {
        styleOverrides: {
          root: {
            backgroundColor: tokens.backgroundPaper,
          },
        },
      },
    },
  };
}

export function createAppTheme(mode: ThemeMode = DEFAULT_THEME_MODE) {
  return createTheme(buildThemeOptions(mode));
}

const theme = createAppTheme();

export default theme;
