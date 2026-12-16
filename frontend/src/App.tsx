import React, { Suspense, lazy, useEffect, useState } from 'react'
import { BrowserRouter as Router, Routes, Route, Navigate, Link, useLocation, useNavigate } from 'react-router-dom'
import { CssBaseline, Box, AppBar, Toolbar, Typography, CircularProgress, Button, Tooltip, Snackbar, Alert, GlobalStyles } from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import {
  Logout as LogoutIcon,
  AutoAwesome as AgentStudioIcon,
  FactCheck as CurationIcon,
  FeedbackOutlined as FeedbackIcon,
  Leaderboard as BenchmarkIcon,
  Home as HomeIcon,
  HelpOutlined as HelpIcon,
  History as HistoryIcon,
  Update as ChangelogIcon,
} from '@mui/icons-material'
import { getVersionDisplay, getFullVersionInfo } from './config/version'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { AuthProvider, useAuth } from './contexts/AuthContext'
import { AgentMetadataProvider } from './contexts/AgentMetadataContext'
import { ThemeModeProvider } from './contexts/ThemeModeContext'
import { getAppBarNavItemSx, isAppBarRouteActive } from './components/common/buttonStyles'
import LogoutDialog from './components/LogoutDialog'
import FeedbackDialog from './components/Chat/FeedbackDialog'
import ThemeModeToggle from './components/ThemeModeToggle'
import WeaviateNavIcon from './components/weaviate/WeaviateNavIcon'
import WeaviateLayout from './components/weaviate/WeaviateLayout'
import BatchNavIcon from './components/BatchNavIcon'
import MaintenanceBanner from './components/MaintenanceBanner'
import ConnectionsHealthBanner from './components/ConnectionsHealthBanner'
import { GLOBAL_TOAST_EVENT, GlobalToastEventDetail } from './lib/globalNotifications'
import { getChatLocalStorageKeys } from './lib/chatCacheKeys'
import { clearAiCurationLocalCache } from './lib/aiCurationLocalCache'
import { submitFeedback } from './services/feedbackService'
import {
  consumeIntendedPath,
  peekIntendedPath,
  saveIntendedPath,
} from './lib/authReturnPath'
import {
  BROWSER_STORAGE_PRESSURE_EVENT,
  safeGetItem,
  safeRemoveItem,
  safeSetItem,
  type BrowserStoragePressureEventDetail,
} from './lib/browserStorage'
import { POPUP_CHANGELOG_ENTRY } from './content/changelog'
import ChangelogDialog from './components/ChangelogDialog'
import { BatchCountsContext, useGlobalPolling } from './features/notifications/useGlobalPolling'
import {
  resetPausedSupplementAutoResumeState,
  subscribePausedSupplementResumeEvents,
} from './features/documents/pausedSupplementAutoResume'
import { notifyQueryClientReset } from './lib/queryClientReset'
import {
  CHAT_RUN_TERMINAL_EVENT,
  type ChatRunTerminalEventDetail,
} from './hooks/useChatStream'
import { getEnvVar } from './utils/env'
import './App.css'

function getQueryStaleTimeMs(): number {
  const value = getEnvVar('VITE_QUERY_STALE_TIME_MS')
  if (value === undefined) return 30_000
  const milliseconds = Number(value)
  if (!/^\d+$/.test(value) || !Number.isSafeInteger(milliseconds)) {
    throw new Error('VITE_QUERY_STALE_TIME_MS must be a non-negative integer.')
  }
  return milliseconds
}

export const queryClient = new QueryClient({
  defaultOptions: { queries: { staleTime: getQueryStaleTimeMs() } },
})
const DEFAULT_GLOBAL_SNACKBAR_AUTO_HIDE_MS = 4000
// Time to read the completion message and use its return action.
const RUN_COMPLETION_TOAST_DURATION_MS = 6000
const DEFAULT_GLOBAL_SNACKBAR_ANCHOR = { vertical: 'bottom', horizontal: 'right' } as const
export const ANSWER_READY_TITLE_PREFIX = 'Answer ready - '
const MAX_FEEDBACK_SESSION_ID_LENGTH = 255

export function buildGlobalFeedbackSessionId(
  userId: string | undefined,
  pathname: string,
): string {
  const trimmedPath = pathname.trim() || '/'
  const normalizedRoute = trimmedPath.replace(/\/+$/, '') || '/'
  if (userId && normalizedRoute === '/') {
    const stored = safeGetItem(
      () => window.localStorage,
      getChatLocalStorageKeys(userId).sessionId,
      { owner: 'chat', quiet: true },
    )
    const activeSessionId = stored.ok ? stored.value?.trim() : ''
    if (activeSessionId) {
      return activeSessionId.slice(0, MAX_FEEDBACK_SESSION_ID_LENGTH)
    }
  }
  return `ui-feedback:${trimmedPath}`.slice(0, MAX_FEEDBACK_SESSION_ID_LENGTH)
}

// Per-environment benchmark portal address. Unset or blank hides the nav link.
export function getBenchmarkPortalUrl(): string | null {
  return getEnvVar('VITE_BENCHMARK_PORTAL_URL')?.trim() || null
}

const APP_THEME_GLOBAL_ALPHA = {
  dark: {
    textMuted: 0.6,
    subtleDivider: 0.08,
    headerShadow: 0.28,
    shadowSm: 0.28,
    focusRing: 0.24,
    iconButtonBg: 0.1,
    iconButtonBorder: 0.2,
    iconButtonColor: 0.72,
    iconButtonHoverBg: 0.2,
    inputBg: 0.22,
    inputBorder: 0.23,
    inputPlaceholder: 0.5,
    sendShadow: 0.3,
    sendShadowHover: 0.4,
    scrollbarTrack: 0.05,
    scrollbarThumb: 0.15,
    scrollbarThumbHover: 0.25,
    linkedFieldBg: 0.12,
    linkedFieldRing: 0.38,
  },
  light: {
    textMuted: 0.56,
    subtleDivider: 0.1,
    headerShadow: 0.16,
    shadowSm: 0.14,
    focusRing: 0.18,
    iconButtonBg: 0.08,
    iconButtonBorder: 0.18,
    iconButtonColor: 0.7,
    iconButtonHoverBg: 0.14,
    inputBg: 0.92,
    inputBorder: 0.22,
    inputPlaceholder: 0.48,
    sendShadow: 0.22,
    sendShadowHover: 0.28,
    scrollbarTrack: 0.06,
    scrollbarThumb: 0.18,
    scrollbarThumbHover: 0.28,
    linkedFieldBg: 0.1,
    linkedFieldRing: 0.28,
  },
} as const

const HomePage = lazy(() => import('./pages/HomePage'))
const OpenReferencePage = lazy(() => import('./pages/OpenReferencePage'))
const AgentStudioPage = lazy(() => import('./pages/AgentStudioPage'))
const BatchPage = lazy(() => import('./pages/BatchPage'))
const ChangelogPage = lazy(() => import('./pages/ChangelogPage'))
const CurationInventoryPage = lazy(() => import('./pages/CurationInventoryPage'))
const CurationWorkspacePage = lazy(() => import('./pages/CurationWorkspacePage'))
const HistoryPage = lazy(() => import('./features/history/HistoryPage'))
const PersistentPdfWorkspaceLayout = lazy(() => import('./components/pdfViewer/PersistentPdfWorkspaceLayout'))
const Settings = lazy(() => import('./pages/weaviate/Settings'))
const DocumentDetail = lazy(() => import('./pages/weaviate/DocumentDetail'))
const DocumentsPage = lazy(() => import('./pages/weaviate/DocumentsPage'))
const AddLiteraturePage = lazy(() => import('./pages/weaviate/AddLiteraturePage'))
const Dashboard = lazy(() => import('./pages/weaviate/Dashboard'))
const EmbeddingsSettings = lazy(() => import('./pages/weaviate/settings/EmbeddingsSettings'))
const DatabaseSettings = lazy(() => import('./pages/weaviate/settings/DatabaseSettings'))
const SchemaSettings = lazy(() => import('./pages/weaviate/settings/SchemaSettings'))
const ChunkingSettings = lazy(() => import('./pages/weaviate/settings/ChunkingSettings'))

function AppThemeGlobalStyles() {
  const theme = useTheme()
  const tone = APP_THEME_GLOBAL_ALPHA[theme.palette.mode]
  const textPrimary = theme.palette.text.primary
  const primaryMain = theme.palette.primary.main
  const warningMain = theme.palette.warning.main
  const userMessage = {
    dark: {
      background: theme.palette.grey[800],
      text: theme.palette.common.white,
    },
    light: {
      background: alpha(primaryMain, 0.12),
      text: textPrimary,
    },
  }[theme.palette.mode]
  const appVariables = {
    '--app-bg': theme.palette.background.default,
    '--app-text': textPrimary,
    '--app-text-secondary': theme.palette.text.secondary,
    '--app-text-muted': alpha(textPrimary, tone.textMuted),
    '--app-divider': theme.palette.divider,
    '--app-subtle-divider': alpha(textPrimary, tone.subtleDivider),
    '--app-primary': primaryMain,
    '--app-primary-hover': theme.palette.primary.dark,
    '--app-primary-contrast': theme.palette.primary.contrastText,
    '--app-warning-bg': warningMain,
    '--app-warning-border': theme.palette.warning.dark,
    '--app-warning-contrast': theme.palette.getContrastText(warningMain),
    '--app-action-disabled-bg': theme.palette.action.disabledBackground,
    '--app-action-disabled-text': theme.palette.action.disabled,
    '--app-header-shadow': `0 2px 4px ${alpha(theme.palette.common.black, tone.headerShadow)}`,
    '--app-shadow-sm': `0 1px 3px ${alpha(theme.palette.common.black, tone.shadowSm)}`,
    '--app-focus-ring': `0 0 0 3px ${alpha(primaryMain, tone.focusRing)}`,
    '--app-user-message-bg': userMessage.background,
    '--app-user-message-text': userMessage.text,
    '--app-assistant-message-bg': theme.palette.secondary.main,
    '--app-assistant-message-text': theme.palette.secondary.contrastText,
    '--app-icon-button-bg': alpha(textPrimary, tone.iconButtonBg),
    '--app-icon-button-border': alpha(textPrimary, tone.iconButtonBorder),
    '--app-icon-button-color': alpha(textPrimary, tone.iconButtonColor),
    '--app-icon-button-hover-bg': alpha(textPrimary, tone.iconButtonHoverBg),
    '--app-icon-button-hover-color': textPrimary,
    '--app-input-bg': alpha(theme.palette.background.paper, tone.inputBg),
    '--app-input-border': alpha(textPrimary, tone.inputBorder),
    '--app-input-placeholder': alpha(textPrimary, tone.inputPlaceholder),
    '--app-send-shadow': `0 2px 4px ${alpha(primaryMain, tone.sendShadow)}`,
    '--app-send-shadow-hover': `0 4px 8px ${alpha(primaryMain, tone.sendShadowHover)}`,
    '--app-scrollbar-track': alpha(textPrimary, tone.scrollbarTrack),
    '--app-scrollbar-thumb': alpha(textPrimary, tone.scrollbarThumb),
    '--app-scrollbar-thumb-hover': alpha(textPrimary, tone.scrollbarThumbHover),
    '--app-linked-field-bg': alpha(primaryMain, tone.linkedFieldBg),
    '--app-linked-field-ring': alpha(primaryMain, tone.linkedFieldRing),
  } as React.CSSProperties

  return (
    <GlobalStyles
      styles={{
        ':root': appVariables,
        html: {
          backgroundColor: theme.palette.background.default,
          color: theme.palette.text.primary,
        },
        body: {
          backgroundColor: theme.palette.background.default,
          color: theme.palette.text.primary,
        },
        '#root': {
          backgroundColor: theme.palette.background.default,
          color: theme.palette.text.primary,
        },
      }}
    />
  )
}

function RouteLoadingFallback() {
  return (
    <Box
      sx={{
        display: 'flex',
        justifyContent: 'center',
        alignItems: 'center',
        minHeight: 240,
        width: '100%',
      }}
    >
      <CircularProgress />
    </Box>
  );
}

function renderLazyRoute(element: React.ReactNode) {
  return (
    <Suspense fallback={<RouteLoadingFallback />}>
      {element}
    </Suspense>
  );
}

/**
 * ProtectedRoutes: Wrapper component that checks authentication before rendering routes
 * If not authenticated, redirects to login
 */
const IdentityResetOwnerContext = React.createContext(false);

function useResetClientStateOnIdentityChange(skip = false): {
  currentUserId: string | null;
  isSwitchingUser: boolean;
} {
  const { isAuthenticated, user } = useAuth();
  const currentUserId = isAuthenticated ? user?.uid ?? null : null;
  const lastAuthenticatedUserIdRef = React.useRef<string | null>(currentUserId);
  const [committedUserId, setCommittedUserId] = useState<string | null>(currentUserId);

  const isSwitchingUser =
    !skip
    && committedUserId !== null
    && currentUserId !== null
    && committedUserId !== currentUserId;

  // Run in useLayoutEffect so identity invalidation fires BEFORE unmounting children's
  // passive useEffect cleanups (preventing previous-user keepalive flush/pause mutations).
  React.useLayoutEffect(() => {
    if (skip) {
      lastAuthenticatedUserIdRef.current = currentUserId;
      setCommittedUserId(currentUserId);
      return;
    }

    const previousUserId = lastAuthenticatedUserIdRef.current;
    if (previousUserId !== null && previousUserId !== currentUserId) {
      queryClient.clear();
      notifyQueryClientReset(queryClient);
      resetPausedSupplementAutoResumeState();
    }

    lastAuthenticatedUserIdRef.current = currentUserId;
    setCommittedUserId(currentUserId);
  }, [currentUserId, skip]);

  return { currentUserId, isSwitchingUser };
}

export function ProtectedRoutes({ children }: { children: React.ReactNode }) {
  const { isAuthenticated, isLoading, authUnavailable, retryAuth, login } = useAuth();
  const { currentUserId, isSwitchingUser } = useResetClientStateOnIdentityChange(false);
  const location = useLocation();
  const navigate = useNavigate();
  const pendingLogoutSuppressionRef = React.useRef(false);
  const currentPath = location.pathname + location.search + location.hash;
  const pendingReturnPath = isAuthenticated && !isLoading ? peekIntendedPath() : null;
  const hasPendingRedirect = pendingReturnPath !== null && pendingReturnPath !== currentPath;

  useEffect(() => {
    // Latch logout suppression in a ref so it survives the auth-state render sequence.
    const justLoggedOut = safeGetItem(() => window.sessionStorage, 'justLoggedOut', {
      owner: 'auth',
      key: 'justLoggedOut',
      workflowCritical: true,
    });
    if (justLoggedOut.ok && justLoggedOut.value === 'true') {
      pendingLogoutSuppressionRef.current = true;
      safeRemoveItem(() => window.sessionStorage, 'justLoggedOut', {
        owner: 'auth',
        key: 'justLoggedOut',
        workflowCritical: true,
      });
    }

    if (isAuthenticated) {
      if (!isLoading) {
        const intendedPath = consumeIntendedPath();
        if (intendedPath && intendedPath !== currentPath) {
          navigate(intendedPath, { replace: true });
        }
      }
      return;
    }

    if (isLoading || authUnavailable) {
      return;
    }

    // Consume the logout suppression exactly once after loading settles.
    if (pendingLogoutSuppressionRef.current) {
      pendingLogoutSuppressionRef.current = false;
      return;
    }

    // Save validated same-origin destination for post-login restoration.
    const savedPath = saveIntendedPath(currentPath);
    login(savedPath ?? undefined);
  }, [isLoading, isAuthenticated, authUnavailable, login, navigate, currentPath]);

  // Show loading spinner while checking auth or restoring post-login destination
  if (isLoading || hasPendingRedirect) {
    return (
      <Box
        sx={{
          display: 'flex',
          justifyContent: 'center',
          alignItems: 'center',
          height: '100vh',
        }}
      >
        <CircularProgress />
      </Box>
    );
  }

  // If authenticated, render children (briefly unmount during a direct user switch so
  // previous-user cleanup and identity reset complete before the next user mounts).
  if (isAuthenticated) {
    if (isSwitchingUser) {
      return null;
    }
    return (
      <IdentityResetOwnerContext.Provider value={true}>
        <React.Fragment key={currentUserId ?? 'anonymous'}>
          {children}
        </React.Fragment>
      </IdentityResetOwnerContext.Provider>
    );
  }

  if (authUnavailable) {
    return (
      <Box
        sx={{
          display: 'flex',
          flexDirection: 'column',
          justifyContent: 'center',
          alignItems: 'center',
          gap: 2,
          height: '100vh',
          p: 3,
        }}
      >
        <Alert severity="warning">
          Authentication service is temporarily unavailable. Please try again.
        </Alert>
        <Button variant="contained" onClick={() => { void retryAuth(); }}>
          Retry
        </Button>
      </Box>
    );
  }

  // If not authenticated and not loading, render nothing (redirect will happen)
  return null;
}

export function AppContent() {
  const { user, logout, isAuthenticated } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const benchmarkPortalUrl = getBenchmarkPortalUrl();
  const normalizedPathname = location.pathname.replace(/\/+$/, '');
  const suppressChangelogDialog =
    normalizedPathname === '/weaviate/add-literature' || normalizedPathname === '/open';
  const hasAncestorIdentityReset = React.useContext(IdentityResetOwnerContext);
  useResetClientStateOnIdentityChange(hasAncestorIdentityReset);
  const [logoutDialogOpen, setLogoutDialogOpen] = useState(false);
  const [changelogDialogOpen, setChangelogDialogOpen] = useState(false);
  const [feedbackDialogOpen, setFeedbackDialogOpen] = useState(false);
  const [globalFeedbackSessionId, setGlobalFeedbackSessionId] = useState<string | null>(null);
  const [globalSnackbar, setGlobalSnackbar] = useState<{
    open: boolean;
    message: string;
    severity: 'success' | 'error' | 'warning' | 'info';
    autoHideDurationMs?: number | null;
    anchorOrigin?: {
      vertical: 'top' | 'bottom';
      horizontal: 'left' | 'center' | 'right';
    };
    showStorageRecoveryAction?: boolean;
    actionLabel?: string;
    actionPath?: string;
  }>({ open: false, message: '', severity: 'info' });
  const seenRunCompletionToastKeysRef = React.useRef<Set<string>>(new Set());
  const changelogStorageKey = user?.uid ? `changelog:last-seen:${user.uid}` : null;

  /**
   * Handle logout confirmation
   * Called when user confirms logout in the dialog
   */
  const handleLogoutConfirm = async () => {
    setLogoutDialogOpen(false);
    await logout();
  };

  const handleOpenGlobalFeedback = React.useCallback(() => {
    const existingSurface = document.querySelector<HTMLElement>('[data-testid="modeless-feedback-surface"]');
    if (existingSurface) {
      const focusTarget = existingSurface.querySelector<HTMLElement>('textarea, input, button') ?? existingSurface;
      focusTarget.focus();
      return;
    }
    if (!user) {
      return;
    }
    setGlobalFeedbackSessionId(buildGlobalFeedbackSessionId(user.uid, location.pathname));
    setFeedbackDialogOpen(true);
  }, [location.pathname, user]);

  const handleGlobalFeedbackSubmit = React.useCallback(async (feedback: {
    session_id: string;
    curator_id: string;
    feedback_text: string;
    trace_ids: string[];
  }) => {
    await submitFeedback(feedback);
  }, []);

  const markLatestChangelogSeen = React.useCallback(() => {
    if (!changelogStorageKey || !POPUP_CHANGELOG_ENTRY) {
      return;
    }
    safeSetItem(() => window.localStorage, changelogStorageKey, POPUP_CHANGELOG_ENTRY.id, {
      owner: 'preferences',
      key: changelogStorageKey,
    });
  }, [changelogStorageKey]);

  const handleChangelogDialogClose = React.useCallback(() => {
    markLatestChangelogSeen();
    setChangelogDialogOpen(false);
  }, [markLatestChangelogSeen]);

  const handleChangelogViewAll = React.useCallback(() => {
    markLatestChangelogSeen();
    setChangelogDialogOpen(false);
    navigate('/changelog');
  }, [markLatestChangelogSeen, navigate]);

  useEffect(() => {
    if (suppressChangelogDialog || !isAuthenticated || !user?.uid || !POPUP_CHANGELOG_ENTRY) {
      setChangelogDialogOpen(false);
      return;
    }

    const key = `changelog:last-seen:${user.uid}`;
    const lastSeenId = safeGetItem(() => window.localStorage, key, {
      owner: 'preferences',
      key,
    });
    if (!lastSeenId.ok || lastSeenId.value !== POPUP_CHANGELOG_ENTRY.id) {
      setChangelogDialogOpen(true);
    }
  }, [isAuthenticated, suppressChangelogDialog, user?.uid]);

  useEffect(() => {
    const onGlobalToast = (event: Event) => {
      const customEvent = event as CustomEvent<GlobalToastEventDetail>;
      const detail = customEvent.detail;
      if (!detail?.message) {
        return;
      }
      setGlobalSnackbar({
        open: true,
        message: detail.message,
        severity: detail.severity ?? 'info',
        autoHideDurationMs: detail.autoHideDurationMs,
        anchorOrigin: detail.anchorOrigin,
        showStorageRecoveryAction: false,
        actionLabel: detail.actionLabel,
        actionPath: detail.actionPath,
      });
    };

    window.addEventListener(GLOBAL_TOAST_EVENT, onGlobalToast as EventListener);
    return () => {
      window.removeEventListener(GLOBAL_TOAST_EVENT, onGlobalToast as EventListener);
    };
  }, []);

  useEffect(() => {
    const onStoragePressure = (event: Event) => {
      const detail = (event as CustomEvent<BrowserStoragePressureEventDetail>).detail;
      if (!detail?.workflowCritical) {
        return;
      }

      setGlobalSnackbar({
        open: true,
        message: 'Browser storage is full or unavailable. Local AI Curation cache was not saved, but server-side documents and chat history are unchanged.',
        severity: 'warning',
        autoHideDurationMs: null,
        anchorOrigin: DEFAULT_GLOBAL_SNACKBAR_ANCHOR,
        showStorageRecoveryAction: true,
        actionLabel: undefined,
        actionPath: undefined,
      });
    };

    window.addEventListener(BROWSER_STORAGE_PRESSURE_EVENT, onStoragePressure as EventListener);
    return () => {
      window.removeEventListener(BROWSER_STORAGE_PRESSURE_EVENT, onStoragePressure as EventListener);
    };
  }, []);

  const handleClearLocalCache = React.useCallback(() => {
    clearAiCurationLocalCache();
    setGlobalSnackbar({
      open: true,
      message: 'AI Curation local cache was cleared. Uploaded PDFs and server-side chat history were not deleted.',
      severity: 'success',
      showStorageRecoveryAction: false,
      actionLabel: undefined,
      actionPath: undefined,
    });
  }, []);

  useEffect(() => {
    // A curator who switched tabs sees in the tab title that their answer is ready.
    const onRunFinished = (event: Event) => {
      const detail = (event as CustomEvent<ChatRunTerminalEventDetail>).detail;
      if (detail?.status !== 'completed' || !document.hidden) {
        return;
      }
      if (!document.title.startsWith(ANSWER_READY_TITLE_PREFIX)) {
        document.title = `${ANSWER_READY_TITLE_PREFIX}${document.title}`;
      }
    };
    const onVisibilityChange = () => {
      if (!document.hidden && document.title.startsWith(ANSWER_READY_TITLE_PREFIX)) {
        document.title = document.title.slice(ANSWER_READY_TITLE_PREFIX.length);
      }
    };
    window.addEventListener(CHAT_RUN_TERMINAL_EVENT, onRunFinished as EventListener);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      window.removeEventListener(CHAT_RUN_TERMINAL_EVENT, onRunFinished as EventListener);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, []);

  useEffect(() => {
    const onChatRunTerminal = (event: Event) => {
      if (normalizedPathname === '') {
        return;
      }

      const detail = (event as CustomEvent<ChatRunTerminalEventDetail>).detail;
      if (!detail?.sessionId) {
        return;
      }

      if (detail.status !== 'completed') {
        return;
      }

      const completionToastKey = `${detail.runKind}:${detail.sessionId}:${detail.eventStreamVersion}:${detail.status}`;
      if (seenRunCompletionToastKeysRef.current.has(completionToastKey)) {
        return;
      }
      seenRunCompletionToastKeysRef.current.add(completionToastKey);

      const isFlowRun = detail.runKind === 'flow';
      setGlobalSnackbar({
        open: true,
        message: isFlowRun ? 'Curation flow finished.' : 'Curation chat finished.',
        severity: 'success',
        autoHideDurationMs: RUN_COMPLETION_TOAST_DURATION_MS,
        anchorOrigin: DEFAULT_GLOBAL_SNACKBAR_ANCHOR,
        showStorageRecoveryAction: false,
        actionLabel: isFlowRun ? 'Open flow' : 'Open chat',
        actionPath: `/?session=${encodeURIComponent(detail.sessionId)}`,
      });
    };

    window.addEventListener(CHAT_RUN_TERMINAL_EVENT, onChatRunTerminal as EventListener);
    return () => {
      window.removeEventListener(CHAT_RUN_TERMINAL_EVENT, onChatRunTerminal as EventListener);
    };
  }, [normalizedPathname]);

  useEffect(() => {
    if (!isAuthenticated || !user?.uid) {
      return
    }
    return subscribePausedSupplementResumeEvents((event) => {
      void queryClient.invalidateQueries({ queryKey: ['pdf-jobs'] })
      if (event.type === 'resumed' && event.job.document_id) {
        void queryClient.invalidateQueries({ queryKey: ['paper-active-jobs', event.job.document_id] })
      } else {
        void queryClient.invalidateQueries({ queryKey: ['paper-active-jobs'] })
      }
    })
  }, [isAuthenticated, user?.uid])

  React.useLayoutEffect(() => {
    setGlobalSnackbar({ open: false, message: '', severity: 'info' });
    setFeedbackDialogOpen(false);
    setGlobalFeedbackSessionId(null);
  }, [isAuthenticated, user?.uid]);

  const batchCounts = useGlobalPolling(isAuthenticated && user?.uid ? user.uid : null, location.pathname,
    notification => setGlobalSnackbar({ open: true, ...notification }));

  const isHomeActive = isAppBarRouteActive(location.pathname, '/');
  const isAgentStudioActive = isAppBarRouteActive(location.pathname, '/agent-studio');
  const isCurationActive = isAppBarRouteActive(location.pathname, '/curation');
  const isHistoryActive = isAppBarRouteActive(location.pathname, '/history');
  const isChangelogActive = isAppBarRouteActive(location.pathname, '/changelog');
  const feedbackNavItemSx = getAppBarNavItemSx(feedbackDialogOpen);

  return (
    <BatchCountsContext.Provider value={batchCounts}>
    <Box
      sx={{
        display: 'flex',
        flexDirection: 'column',
        height: '100vh',
        overflow: 'hidden',
        bgcolor: 'background.default',
        color: 'text.primary',
      }}
    >
      <AppBar position="fixed" sx={{ zIndex: (theme) => theme.zIndex.drawer + 1 }}>
        <Toolbar
          sx={{
            gap: { xs: 1, md: 0 },
            overflowX: { xs: 'auto', md: 'visible' },
            overflowY: 'hidden',
            whiteSpace: 'nowrap',
            '&::-webkit-scrollbar': {
              display: 'none',
            },
            scrollbarWidth: 'none',
          }}
        >
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexGrow: { xs: 0, md: 1 }, flexShrink: 0 }}>
            <Typography
              variant="h1"
              component={Link}
              to="/"
              noWrap
              sx={{
                textDecoration: 'none',
                color: 'inherit',
                cursor: 'pointer',
                // Cap the title only on phones, where the toolbar scrolls sideways.
                // From tablet width up it must show in full; a fixed cap here
                // truncated "Alliance AI-Assisted Curation Interface" on desktop.
                maxWidth: { xs: 220, sm: 300, md: 'none' },
                fontSize: { xs: '1.25rem', md: '1.25rem', lg: '1.5rem' },
                '&:hover': {
                  opacity: 0.9
                }
              }}
            >
              Alliance AI-Assisted Curation Interface
            </Typography>
            <Tooltip title={getFullVersionInfo()} arrow>
              <Typography
                variant="caption"
                sx={{
                  opacity: 1,
                  // AppBar is the fixed deep-blue bar in both modes, so use white
                  // (not text.primary, which is dark in light mode) for legibility.
                  color: (theme) => theme.palette.common.white,
                  fontSize: '0.7rem',
                  fontFamily: 'monospace',
                  backgroundColor: (theme) => alpha(theme.palette.common.white, 0.1),
                  px: 0.75,
                  py: 0.25,
                  borderRadius: 0.5,
                  cursor: 'default',
                  '&:hover': {
                    backgroundColor: (theme) => alpha(theme.palette.common.white, 0.16),
                  }
                }}
              >
                {getVersionDisplay()}
              </Typography>
            </Tooltip>
          </Box>
          <Box
            component={Link}
            to="/"
            aria-current={isHomeActive ? 'page' : undefined}
            sx={getAppBarNavItemSx(isHomeActive)}
          >
            <HomeIcon fontSize="small" />
            <Typography variant="body2">Home</Typography>
          </Box>
          <Box
            component={Link}
            to="/agent-studio"
            aria-current={isAgentStudioActive ? 'page' : undefined}
            sx={getAppBarNavItemSx(isAgentStudioActive)}
          >
            <AgentStudioIcon fontSize="small" />
            <Typography variant="body2">Agent Studio</Typography>
          </Box>
          <WeaviateNavIcon />
          <BatchNavIcon />
          <Box
            component={Link}
            to="/curation"
            aria-current={isCurationActive ? 'page' : undefined}
            sx={getAppBarNavItemSx(isCurationActive)}
          >
            <CurationIcon fontSize="small" />
            <Typography variant="body2">Curation</Typography>
          </Box>
          {benchmarkPortalUrl && (
            <Box
              component="a"
              href={benchmarkPortalUrl}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="Benchmark (opens in a new tab)"
              sx={getAppBarNavItemSx(false)}
            >
              <BenchmarkIcon fontSize="small" />
              <Typography variant="body2">Benchmark</Typography>
            </Box>
          )}
          <Box
            component={Link}
            to="/history"
            aria-current={isHistoryActive ? 'page' : undefined}
            sx={getAppBarNavItemSx(isHistoryActive)}
          >
            <HistoryIcon fontSize="small" />
            <Typography variant="body2">Chat History</Typography>
          </Box>
          <Box
            component={Link}
            to="/changelog"
            aria-current={isChangelogActive ? 'page' : undefined}
            sx={getAppBarNavItemSx(isChangelogActive)}
          >
            <ChangelogIcon fontSize="small" />
            <Typography variant="body2">Changelog</Typography>
          </Box>
          <Box
            component="a"
            href="https://github.com/alliance-genome/agr_ai_curation/blob/main/docs/curator/README.md"
            target="_blank"
            rel="noopener noreferrer"
            sx={getAppBarNavItemSx(false)}
          >
            <HelpIcon fontSize="small" />
            <Typography variant="body2">Help</Typography>
          </Box>
          {user && (
            <Box
              component="button"
              type="button"
              onClick={handleOpenGlobalFeedback}
              aria-label="Feedback"
              sx={[
                ...(Array.isArray(feedbackNavItemSx) ? feedbackNavItemSx : [feedbackNavItemSx]),
                { border: 0, font: 'inherit' },
              ]}
            >
              <FeedbackIcon fontSize="small" />
              <Typography variant="body2">Feedback</Typography>
            </Box>
          )}
          <ThemeModeToggle />

          {/* T045: User Identity Display */}
          {user && (
            <Typography
              variant="body2"
              sx={{
                marginLeft: 2,
                marginRight: 2,
                opacity: 0.9,
              }}
            >
              {user.name || user.email || user.uid}
            </Typography>
          )}

          {/* T043: Logout Button */}
          <Button
            color="inherit"
            onClick={() => setLogoutDialogOpen(true)}
            startIcon={<LogoutIcon />}
            sx={{
              marginLeft: 1,
            }}
          >
            Logout
          </Button>
        </Toolbar>
      </AppBar>
      <Toolbar /> {/* This creates spacing for the fixed AppBar */}

      {/* T044: Logout Confirmation Dialog */}
      <LogoutDialog
        open={logoutDialogOpen}
        onClose={() => setLogoutDialogOpen(false)}
        onConfirm={handleLogoutConfirm}
      />
      <ChangelogDialog
        open={changelogDialogOpen}
        entry={POPUP_CHANGELOG_ENTRY}
        onClose={handleChangelogDialogClose}
        onViewAll={handleChangelogViewAll}
      />
      {feedbackDialogOpen && user && globalFeedbackSessionId && (
        <FeedbackDialog
          open={feedbackDialogOpen}
          onClose={() => setFeedbackDialogOpen(false)}
          sessionId={globalFeedbackSessionId}
          curatorId={user.email || user.uid}
          onSubmit={handleGlobalFeedbackSubmit}
        />
      )}

      <Box
        component="main"
        sx={{
          flex: 1,
          display: 'flex',
          minHeight: 0,
          overflow: 'hidden',
          bgcolor: 'background.default',
          color: 'text.primary',
        }}
      >
        <Routes>
          <Route path="/open" element={renderLazyRoute(<OpenReferencePage />)} />
          <Route path="/history" element={renderLazyRoute(<HistoryPage />)} />
          <Route path="/changelog" element={renderLazyRoute(<ChangelogPage />)} />
          {/* Agent metadata (a multi-megabyte registry) is needed only in Agent Studio.
              The provider sits outside Suspense so the fetch starts while the page loads. */}
          <Route
            path="/agent-studio"
            element={<AgentMetadataProvider>{renderLazyRoute(<AgentStudioPage />)}</AgentMetadataProvider>}
          />
          <Route path="/batch" element={renderLazyRoute(<BatchPage />)} />
          <Route path="/curation" element={renderLazyRoute(<CurationInventoryPage />)} />
          <Route element={renderLazyRoute(<PersistentPdfWorkspaceLayout />)}>
            <Route index element={renderLazyRoute(<HomePage />)} />
            <Route
              path="curation/:sessionId"
              element={renderLazyRoute(<CurationWorkspacePage />)}
            />
            <Route
              path="curation/:sessionId/:candidateId"
              element={renderLazyRoute(<CurationWorkspacePage />)}
            />
          </Route>
          <Route path="/pdf-viewer" element={
            <Box sx={{
              width: '100%',
              display: 'flex',
              justifyContent: 'center',
              alignItems: 'center',
              padding: 2,
              bgcolor: 'background.default',
              color: 'text.primary',
            }}>
              <Typography variant="h2" sx={{
                color: "inherit"
              }}>
                PDF Viewer - Coming Soon
              </Typography>
            </Box>
          } />
          <Route path="/weaviate/*" element={<WeaviateLayout />}>
            <Route index element={<Navigate to="/weaviate/documents" replace />} />
            <Route path="documents" element={renderLazyRoute(<DocumentsPage />)} />
            {/* The legacy import-mock alias was removed after /weaviate/add-literature became canonical in ALL-654. */}
            <Route path="add-literature" element={renderLazyRoute(<AddLiteraturePage />)} />
            <Route path="documents/:id" element={renderLazyRoute(<DocumentDetail />)} />
            <Route path="dashboard" element={renderLazyRoute(<Dashboard />)} />
            <Route path="settings" element={renderLazyRoute(<Settings />)} />
            <Route path="settings/embeddings" element={renderLazyRoute(<EmbeddingsSettings />)} />
            <Route path="settings/database" element={renderLazyRoute(<DatabaseSettings />)} />
            <Route path="settings/schema" element={renderLazyRoute(<SchemaSettings />)} />
            <Route path="settings/chunking" element={renderLazyRoute(<ChunkingSettings />)} />
          </Route>
        </Routes>
      </Box>

      <Snackbar
        open={globalSnackbar.open}
        autoHideDuration={
          globalSnackbar.autoHideDurationMs === null
            ? null
            : globalSnackbar.autoHideDurationMs ?? DEFAULT_GLOBAL_SNACKBAR_AUTO_HIDE_MS
        }
        onClose={() => setGlobalSnackbar((prev) => ({ ...prev, open: false }))}
        anchorOrigin={globalSnackbar.anchorOrigin ?? DEFAULT_GLOBAL_SNACKBAR_ANCHOR}
      >
        <Alert
          severity={globalSnackbar.severity}
          onClose={() => setGlobalSnackbar((prev) => ({ ...prev, open: false }))}
          action={globalSnackbar.showStorageRecoveryAction ? (
            <Button
              color="inherit"
              size="small"
              onClick={handleClearLocalCache}
            >
              Clear local cache
            </Button>
          ) : globalSnackbar.actionLabel && globalSnackbar.actionPath ? (
            <Button
              color="inherit"
              size="small"
              onClick={() => {
                const actionPath = globalSnackbar.actionPath;
                setGlobalSnackbar((prev) => ({ ...prev, open: false }));
                if (actionPath) {
                  navigate(actionPath);
                }
              }}
            >
              {globalSnackbar.actionLabel}
            </Button>
          ) : undefined}
          sx={{ width: '100%' }}
        >
          {globalSnackbar.message}
        </Alert>
      </Snackbar>
    </Box>
    </BatchCountsContext.Provider>
  );
}

function App() {
  return (
    <ThemeModeProvider>
      <CssBaseline enableColorScheme />
      <AppThemeGlobalStyles />
      <MaintenanceBanner />
      <QueryClientProvider client={queryClient}>
        <ConnectionsHealthBanner />
        <Router>
          <AuthProvider>
            <ProtectedRoutes>
              <AppContent />
            </ProtectedRoutes>
          </AuthProvider>
        </Router>
      </QueryClientProvider>
    </ThemeModeProvider>
  )
}

export default App
