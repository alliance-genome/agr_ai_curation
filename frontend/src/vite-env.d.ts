/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS?: string;
  readonly VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS?: string;
  readonly VITE_QUERY_STALE_TIME_MS?: string;
  readonly VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS?: string;
  readonly VITE_GLOBAL_POLL_OVERLAP_MS: string;
  readonly VITE_GLOBAL_POLL_PAGE_SIZE: string;
  readonly VITE_GLOBAL_POLL_TIMEOUT_MS: string;
  readonly VITE_GLOBAL_POLL_INTERVAL_MS: string;
  readonly VITE_DEV_MODE: string;
  readonly VITE_DEV_USER_SUB: string;
  readonly VITE_DEV_USER_EMAIL: string;
  readonly VITE_DEV_USER_NAME: string;
  readonly VITE_DEV_USER_GROUPS: string;
  readonly VITE_APP_VERSION: string;
  readonly VITE_GIT_SHA: string;
  readonly VITE_AI_CURATION_CHAT_MESSAGE_CACHE_MAX_ENTRIES: string;
  readonly VITE_AI_CURATION_CHAT_TRANSCRIPT_MAX_PAGES: string;
  readonly VITE_AI_CURATION_CHAT_RENDER_CACHE_MAX_ENTRIES: string;
  readonly VITE_AI_CURATION_BATCH_AUDIT_CACHE_MAX_ENTRIES: string;
  readonly VITE_AI_CURATION_DRAFT_AUTOSAVE_MAX_ATTEMPTS: string;
  readonly VITE_AI_CURATION_DRAFT_AUTOSAVE_RETRY_DELAY_MS: string;
  readonly VITE_BATCH_STREAM_RECONNECT_INITIAL_MS?: string;
  readonly VITE_BATCH_STREAM_RECONNECT_MAX_MS?: string;
  readonly VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS?: string;
  readonly VITE_CHAT_STREAM_RECOVERY_DELAY_MS?: string;
  readonly VITE_BENCHMARK_PORTAL_URL?: string;
  readonly VITE_PDF_UPLOAD_MAX_SELECTED_FILES: string;
  readonly VITE_PDF_JOB_WINDOW_DAYS: string;
  readonly VITE_PDF_JOB_LIMIT: string;
  readonly VITE_PDF_JOB_FALLBACK_POLL_INTERVAL_MS: string;
  readonly VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS?: string;
  readonly VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS?: string;
  readonly VITE_SUPPLEMENT_RESUME_LEASE_MS?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
