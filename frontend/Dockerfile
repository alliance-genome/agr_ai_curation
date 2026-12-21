# Multi-stage Dockerfile for React/Vite frontend with Nginx

# Stage 1: Build the React app
FROM public.ecr.aws/docker/library/node:24.22.3-alpine@sha256:116b800c3754b440ee0aa3ed2f20f5bf3d99a554bfd9adeea09ea8017f6e85f5 AS builder

WORKDIR /app

# Copy package files
COPY package.json package-lock.json* ./

# Install dependencies
RUN npm ci

# Copy source code
COPY . .

# Keep build-only arguments after npm ci: RUN implicitly includes in-scope ARGs
# in its cache identity, even when the shell command does not reference them.
# Build arguments for Vite environment variables (VITE_* prefix)
ARG VITE_DEV_MODE=true
ARG VITE_GIT_SHA=unknown
ARG VITE_AI_CURATION_DRAFT_AUTOSAVE_MAX_ATTEMPTS=2
ARG VITE_AI_CURATION_DRAFT_AUTOSAVE_RETRY_DELAY_MS=0
ARG VITE_AI_CURATION_CHAT_TRANSCRIPT_MAX_PAGES=50
ARG VITE_PDF_UPLOAD_MAX_SELECTED_FILES=10
ARG VITE_PDF_JOB_WINDOW_DAYS=7
ARG VITE_GLOBAL_POLL_INTERVAL_MS=10000
ARG VITE_GLOBAL_POLL_TIMEOUT_MS=15000
ARG VITE_GLOBAL_POLL_PAGE_SIZE=20
ARG VITE_GLOBAL_POLL_OVERLAP_MS=60000
ARG VITE_PDF_JOB_LIMIT=50
ARG VITE_PDF_JOB_FALLBACK_POLL_INTERVAL_MS=5000
ARG VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS=15000

# Build the app for production with environment variables
# Vite embeds VITE_* environment variables at build time
# Version is auto-extracted from package.json; SHA can be passed as build arg
ENV VITE_DEV_MODE=$VITE_DEV_MODE
ENV VITE_GIT_SHA=$VITE_GIT_SHA
ENV VITE_AI_CURATION_DRAFT_AUTOSAVE_MAX_ATTEMPTS=$VITE_AI_CURATION_DRAFT_AUTOSAVE_MAX_ATTEMPTS
ENV VITE_AI_CURATION_DRAFT_AUTOSAVE_RETRY_DELAY_MS=$VITE_AI_CURATION_DRAFT_AUTOSAVE_RETRY_DELAY_MS
ENV VITE_AI_CURATION_CHAT_TRANSCRIPT_MAX_PAGES=$VITE_AI_CURATION_CHAT_TRANSCRIPT_MAX_PAGES
ENV VITE_PDF_UPLOAD_MAX_SELECTED_FILES=$VITE_PDF_UPLOAD_MAX_SELECTED_FILES
ENV VITE_PDF_JOB_WINDOW_DAYS=$VITE_PDF_JOB_WINDOW_DAYS
ENV VITE_GLOBAL_POLL_INTERVAL_MS=$VITE_GLOBAL_POLL_INTERVAL_MS
ENV VITE_GLOBAL_POLL_TIMEOUT_MS=$VITE_GLOBAL_POLL_TIMEOUT_MS
ENV VITE_GLOBAL_POLL_PAGE_SIZE=$VITE_GLOBAL_POLL_PAGE_SIZE
ENV VITE_GLOBAL_POLL_OVERLAP_MS=$VITE_GLOBAL_POLL_OVERLAP_MS
ENV VITE_PDF_JOB_LIMIT=$VITE_PDF_JOB_LIMIT
ENV VITE_PDF_JOB_FALLBACK_POLL_INTERVAL_MS=$VITE_PDF_JOB_FALLBACK_POLL_INTERVAL_MS
ENV VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS=$VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS
RUN export VITE_APP_VERSION=$(node -p "require('./package.json').version") && \
    echo "Building version: $VITE_APP_VERSION (SHA: $VITE_GIT_SHA)" && \
    npm run build && \
    node -e 'const fs = require("fs"); const raw = process.env.VITE_DEV_MODE; if (raw !== "true" && raw !== "false") throw new Error("VITE_DEV_MODE must be true or false"); fs.writeFileSync("dist/build-metadata.json", JSON.stringify({ schema_version: 1, vite_dev_mode: raw === "true", git_sha: process.env.VITE_GIT_SHA }) + "\n")'

# Stage 2: Configure the Nginx runtime independently so the rendered proxy
# contract can be tested without rebuilding the frontend assets.
# Use the upstream official image; ECR metadata requests can exhaust its data limit.
FROM docker.io/library/nginx:alpine AS nginx-runtime-base

ENV PDF_MAX_FILE_SIZE_BYTES=524288000
ENV VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS=3
ENV VITE_CHAT_STREAM_RECOVERY_DELAY_MS=1000
ENV VITE_BATCH_STREAM_RECONNECT_INITIAL_MS=1000
ENV VITE_BATCH_STREAM_RECONNECT_MAX_MS=30000
ENV VITE_QUERY_STALE_TIME_MS=30000
ENV VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS=2048
ENV VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS=16384
ENV VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS=15000
ENV VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS=300000
ENV VITE_SUPPLEMENT_RESUME_LEASE_MS=15000
ENV VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS=15000
ENV FRONTEND_RUNTIME_CONFIG_KEYS="VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS VITE_CHAT_STREAM_RECOVERY_DELAY_MS VITE_BATCH_STREAM_RECONNECT_INITIAL_MS VITE_BATCH_STREAM_RECONNECT_MAX_MS VITE_QUERY_STALE_TIME_MS VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS VITE_SUPPLEMENT_RESUME_LEASE_MS VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS"
ENV NGINX_ENVSUBST_FILTER="^PDF_MAX_FILE_SIZE_BYTES$"

# Render the runtime limit through the official Nginx entrypoint after first
# validating that the value is a positive byte count.
COPY nginx.conf /etc/nginx/templates/default.conf.template
COPY docker-entrypoint.d/05-validate-pdf-limit.sh /docker-entrypoint.d/05-validate-pdf-limit.sh
COPY docker-entrypoint.d/10-generate-runtime-config.sh /docker-entrypoint.d/10-generate-runtime-config.sh
RUN chmod 755 \
    /docker-entrypoint.d/05-validate-pdf-limit.sh \
    /docker-entrypoint.d/10-generate-runtime-config.sh

# Stage 3: Serve the built application with the configured Nginx runtime.
FROM nginx-runtime-base

# Remove default nginx website
RUN rm -rf /usr/share/nginx/html/*

# Copy built assets from builder stage
COPY --from=builder /app/dist /usr/share/nginx/html

# Expose port 80
EXPOSE 80

# Start nginx
CMD ["nginx", "-g", "daemon off;"]
