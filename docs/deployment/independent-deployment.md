# Independent Deployment

Last updated: 2026-08-15

## Scope

This guide covers standalone deployment of `agr_ai_curation` outside Alliance production infrastructure.

Related guide:

- [Modular Packages and Upgrades](modular-packages.md) for the installed runtime
  layout, package authoring contract, collision behavior, standard upgrades,
  and repo-install migration.

## Published images

The standalone stack now expects `backend`, `frontend`, and `trace_review_backend` to run from published images instead of local source builds.

- Canonical backend image repository: `public.ecr.aws/v4p5b7m9/agr-ai-curation-backend`
- Canonical frontend image repository: `public.ecr.aws/v4p5b7m9/agr-ai-curation-frontend`
- Canonical trace review image repository: `public.ecr.aws/v4p5b7m9/agr-ai-curation-trace-review-backend`
- `publish-images.yml` publishes multi-arch (`linux/amd64` and `linux/arm64`) backend/frontend/trace-review runtime images from `main` as `latest` plus `sha-<shortsha>` for dev and local-server validation
- Pushed `vX.Y.Z` tags publish multi-arch (`linux/amd64` and `linux/arm64`) versioned backend/frontend/trace-review runtime images tagged `vX.Y.Z`
- Tagged releases also attach `core-vX.Y.Z.tar.gz`, `alliance-vX.Y.Z.tar.gz`,
  `env.standalone-vX.Y.Z`, and `release-manifest-vX.Y.Z.json` so
  installer/release consumers can pin exact image refs instead of a floating
  `latest` lane; the consolidated manifest records each image's multi-arch
  index `digest` alongside its per-architecture `platform_digests`

## Compose file

`docker-compose.production.yml` is the sole production Compose contract.

- `docker-compose.production.yml` is the published-image path with modular runtime/data mounts
- `make prod` is the supported repository-checkout launch command. It renders
  the effective config, runs the fail-closed production preflight, and only then
  starts the published-image stack.
- The standalone installer invokes the same preflight and the same Compose file.
- `docker compose --env-file ~/.agr_ai_curation/.env -f docker-compose.production.yml config`
  is a diagnostic render command, not an alternate deployment path.
- Production app image tags must be pinned to `vX.Y.Z` or `sha-<shortsha>`;
  stateful service images are pinned by digest in the Compose contract.
- Production requires secure cookies, non-development auth, strict external and
  literature health checks, authenticated Weaviate, and no host-published data
  service ports. Unsafe env overrides stop the preflight.

## Langfuse object storage (AWS S3 vs `local-s3` profile)

`docker-compose.production.yml` defaults to native AWS S3 for Langfuse event,
media, and batch-export object storage and does **not** start a local S3
container unless you opt in to the `local-s3` Compose profile.

- **AWS S3 mode (default for AWS dev/prod):**
  - Do not include `local-s3` in `COMPOSE_PROFILES`.
  - Set both `LANGFUSE_S3_EVENT_UPLOAD_BUCKET` and
    `LANGFUSE_S3_MEDIA_UPLOAD_BUCKET` (both are required by production
    preflight). Set `LANGFUSE_S3_BATCH_EXPORT_BUCKET` when
    `LANGFUSE_S3_BATCH_EXPORT_ENABLED=true`.
  - Set `LANGFUSE_S3_*_REGION` (defaults to `us-east-1`) and keep
    `LANGFUSE_S3_*_FORCE_PATH_STYLE=false`.
  - Leave `LANGFUSE_S3_*_ENDPOINT`, `LANGFUSE_S3_*_ACCESS_KEY_ID`, and
    `LANGFUSE_S3_*_SECRET_ACCESS_KEY` blank/unset to use EC2 IMDSv2 IAM instance
    profile credentials and standard regional AWS S3 endpoints (or set both
    access and secret keys together for static credentials).
- **Local S3 mode (`local-s3` Compose profile):**
  - Enabled automatically by `scripts/install/lib/templates/env.standalone` via
    `COMPOSE_PROFILES=local-s3`. When also enabling the bundled local reranker,
    combine profiles with commas (`COMPOSE_PROFILES=local-s3,local-reranker`);
    Stage 2 of the standalone installer configures this automatically when
    `RERANK_PROVIDER=local_transformers` targets `http://reranker-transformers:8080`.
  - Runs the pinned multi-arch RustFS S3-compatible image under the `minio`
    service name, with `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`,
    `LANGFUSE_S3_*_ENDPOINT=http://minio:9000`, and
    `LANGFUSE_S3_*_FORCE_PATH_STYLE=true`, backed by a dedicated
    `langfuse_rustfs_data` Docker volume.
  - Preflight fails closed if `LANGFUSE_S3_EVENT_UPLOAD_BUCKET` or
    `LANGFUSE_S3_MEDIA_UPLOAD_BUCKET` is empty (or
    `LANGFUSE_S3_BATCH_EXPORT_BUCKET` when batch exports are enabled), if any
    `LANGFUSE_S3_*_ENDPOINT` targets `http://minio:9000` without `local-s3`
    enabled, if `local-s3` is enabled without local `minio` endpoints or
    `FORCE_PATH_STYLE=true`, if `MINIO_ROOT_PASSWORD` is missing or a
    placeholder when `local-s3` is enabled, or if only one half of a static key
    pair is set.
  - **Upgrading existing local dev checkouts or standalone `local-s3` installs
    from legacy MinIO:** RustFS mounts the fresh `langfuse_rustfs_data` volume
    so any pre-existing `langfuse_minio_data` volume is left untouched and never
    overwritten. If you need to keep existing objects from legacy MinIO, copy
    the bucket contents at the S3 API level (for example with `aws s3 sync` or
    an S3 client) into the new RustFS bucket (or your target AWS S3 bucket) and
    verify object counts and readability before retiring the old volume. Only
    remove `langfuse_minio_data` once objects are verified or when the local
    data is explicitly disposable.

## Search index (Weaviate) engine version

The repository pins the search index engine that the Alliance production
service runs: `semitechnologies/weaviate:1.31.18` by tag and digest, in every
compose file. The backend and the benchmark worker read
`WEAVIATE_EXPECTED_VERSION` (set next to the image in each compose file) and
refuse to start when the server reports a different version.

- An install may run a different engine through its own override. The override
  must set both the `weaviate` image and `WEAVIATE_EXPECTED_VERSION` on
  `backend` and `benchmark_worker`, to the same version. The production
  preflight fails when they differ.
- Moving an existing data directory to an OLDER engine is a downgrade, and its
  safety is not established. The check above does not catch it: after a
  downgrade the server reports the pinned version, so startup passes. Two cases
  in particular:
  - Installs from `docker-compose.production.yml`: that file moved from 1.32.10
    to 1.31.18 in 0.12.0. If your data was written by 1.32.10 or newer, keep
    your engine with an override (image and `WEAVIATE_EXPECTED_VERSION`
    together), or restore your data into a fresh 1.31.18 server. Do not open it
    with 1.31.18.
  - Developer machines: `docker-compose.yml` used `latest` before 0.12.0. If
    your local `weaviate_data` was written by a newer `latest`, recreate it (and
    re-upload test papers) rather than reopening it on 1.31.18.

Release note for outside installs (0.12.0): the search index image is now
pinned to Weaviate 1.31.18 in every compose file, and the backend refuses to
start on any other engine version. If your install runs a newer engine, set the
image and `WEAVIATE_EXPECTED_VERSION` together in your own override before you
deploy; do not open data written by a newer engine with 1.31.18.

On upgrade to 0.13.0, Compose recreates the Weaviate container with
`AUTOSCHEMA_ENABLED=false` and reuses its data volume. Writes to an undeclared
collection or property now fail. The backend creates missing collections from
its explicit schema at startup.

## Installed runtime layout

The standalone installer seeds the modular runtime under
`~/.agr_ai_curation/`.

- Secrets + image tags: `~/.agr_ai_curation/.env`
- Selected package profile state: `~/.agr_ai_curation/.install_package_profile.env`
- Runtime config: `~/.agr_ai_curation/runtime/config`
- Package/tool/Agent Studio prompt selections: `~/.agr_ai_curation/runtime/config/overrides.yaml`
- Runtime packages: `~/.agr_ai_curation/runtime/packages`
- Default shipped package directory: `~/.agr_ai_curation/runtime/packages/core`
- Optional shipped Alliance defaults directory: `~/.agr_ai_curation/runtime/packages/alliance`
- Runtime state: `~/.agr_ai_curation/runtime/state`
- Package-runner virtualenvs: `~/.agr_ai_curation/runtime/state/package_runner/<package_id>/venv`
- Host data directories: `~/.agr_ai_curation/data/pdf_storage`, `~/.agr_ai_curation/data/file_outputs`, `~/.agr_ai_curation/data/weaviate`

`scripts/install/install.sh --image-tag <tag>` can be used to pin the published backend/frontend/trace-review images to a specific release tag during installation.
Without an explicit override, Stage 2 resolves the checked-out repo to an exact published image tag when possible:

- exact `vX.Y.Z` when `HEAD` is a tagged release
- `sha-<shortsha>` for ordinary Git checkouts such as `main`
- checked-in template defaults when Git metadata is unavailable

For tagged releases, prefer the exact `vX.Y.Z` tag or image digests from the release manifest (or use the attached `env.standalone-vX.Y.Z` asset) instead of a floating `latest` lane.

## Package install profiles

Stage 2 of `scripts/install/install.sh` prompts:

```text
Package profile [1=core only, 2=core + alliance]
```

- `core only` is the default profile. It seeds only `agr.core` (Alliance Core),
  records `INSTALL_PACKAGE_IDS=agr.core` in
  `~/.agr_ai_curation/.install_package_profile.env`, and is expected to start
  healthy.
  Agent Studio uses the neutral prompt exported by `agr.core`.
- `core + alliance` seeds both `agr.core` (Alliance Core) and `agr.alliance`
  (Alliance Defaults), restoring the richer shipped AGR/Alliance specialist and
  tool catalog.
  The shipped runtime selection activates the richer Agent Studio prompt
  exported by `agr.alliance`.
- You can add `agr.alliance` later by re-running Stage 2:

  ```bash
  scripts/install/install.sh --from-stage 2 --package-profile core-plus-alliance
  ```

  On every rerun—including key or reranker rotation—Stage 2 stops if
  `runtime/config/overrides.yaml` has operator-added package, tool, or prompt
  selections. Reconcile them by preserving and moving the file aside,
  rerunning Stage 2 to create the Alliance profile template, and then merging
  the operator-owned entries into that template. The installer never silently
  replaces a customized overrides file.

On a healthy `core only` install, the main chat still starts in core-only mode
but without the domain specialist/tool catalog. Agent Studio derives its core
catalog from `agr.core`: `task_input`, `supervisor`, `curation_prep`, and
`curation_handoff`. The generic `curation_handoff` terminal remains available,
while domain extraction and validation agents require another package.

## Upgrading a standard standalone install

When the existing deployment already runs from `~/.agr_ai_curation/`:

1. Pull the updated release checkout or unpack the updated release bundle.
2. Back up `~/.agr_ai_curation/.env`, `~/.agr_ai_curation/runtime/config/`,
   and any custom package directories under
   `~/.agr_ai_curation/runtime/packages/`.
3. Move any long-lived customizations out of the shipped package directories
   before upgrading. Stage 2 refreshes `agr.core`, refreshes `agr.alliance`
   when the selected profile includes it, and re-seeds the runtime config
   files.
4. Re-run the installer from Stage 2:

   ```bash
   scripts/install/install.sh --from-stage 2 --image-tag vX.Y.Z
   ```

5. Stage 2 is interactive today: it backs up `~/.agr_ai_curation/.env`,
   recreates it from `scripts/install/lib/templates/env.standalone`, and
   prompts again for the package profile and provider/API keys. If your
   deployment uses OIDC, Stage 3 also re-prompts for issuer/client/secret
   values. Reconcile any local `.env` or runtime-config changes from your
   backup after the refresh completes, and treat this as a manual checkpoint
   when automating upgrades.

Use `--from-stage 6` only for restart/verification work. It does not refresh
the packaged runtime content.

## Migrating an existing repo-based install

Use `scripts/install/migrate_repo_install.sh` before switching a repo-coupled deployment to `docker-compose.production.yml`.

Examples:

```bash
# Preview the migration without writing files
scripts/install/migrate_repo_install.sh --dry-run

# Copy repo-local config/data into ~/.agr_ai_curation and patch ~/.agr_ai_curation/.env
scripts/install/migrate_repo_install.sh --apply
```

What the helper does:

- Copies repo-local deployment config into `~/.agr_ai_curation/runtime/config`
- Copies the shipped `packages/core` and `packages/alliance` directories plus
  any additional package-backed content into
  `~/.agr_ai_curation/runtime/packages`
- Copies repo-local mutable data into `~/.agr_ai_curation/data/*`
- Patches `~/.agr_ai_curation/.env` with the standalone host-directory variables when a repo `.env` already exists
- Accepts the unchanged shipped Alliance `config/overrides.yaml`, but refuses
  automatic migration when that source file is customized; preserve it,
  leave a running deployment's checkout unchanged, and migrate from a stopped
  or copied checkout with the file moved aside. Then reconcile its
  operator-owned entries with the installed profile template

Custom local code handling:

- If repo-local custom agents, modified shipped `packages/core` or
  `packages/alliance` content, repo-local custom tool sources, or extra
  non-package code directories are detected, the helper preserves them under
  `~/.agr_ai_curation/migration/legacy_local`
- In that case `--apply` exits with `MIGRATION_STATUS=manual_review_required` and a non-zero status so the upgrade cannot look clean by accident
- Review the preserved scaffold and package/binding templates before mounting any legacy local code into `runtime/packages`

## Trace review diagnostics service

`trace_review_backend` is part of the supported standalone diagnostics story and starts in the main Compose stack by default.

- The main backend reaches it through `TRACE_REVIEW_URL=http://trace_review_backend:8001`
- The service uses standard Docker bridge networking in standalone deployment
- Default standalone Langfuse connectivity is `http://langfuse:3000`, not `network_mode: host`
- `network_mode: host` remains a local-development convenience in `trace_review/docker-compose.yml`; it is not the supported standalone production model

## Required trace review environment

The authoritative standalone template is `scripts/install/lib/templates/env.standalone`.

Key values:

- `BACKEND_IMAGE=public.ecr.aws/v4p5b7m9/agr-ai-curation-backend`
- `BACKEND_IMAGE_TAG=CHANGE_ME_PINNED_RELEASE_TAG` (installer replaces it)
- `FRONTEND_IMAGE=public.ecr.aws/v4p5b7m9/agr-ai-curation-frontend`
- `FRONTEND_IMAGE_TAG=CHANGE_ME_PINNED_RELEASE_TAG` (installer replaces it)
- `TRACE_REVIEW_BACKEND_IMAGE=public.ecr.aws/v4p5b7m9/agr-ai-curation-trace-review-backend`
- `TRACE_REVIEW_BACKEND_IMAGE_TAG=CHANGE_ME_PINNED_RELEASE_TAG` (installer replaces it)
- `TRACE_REVIEW_URL=http://trace_review_backend:8001`
- `TRACE_REVIEW_LANGFUSE_HOST=http://langfuse:3000`
- `TRACE_REVIEW_LANGFUSE_LOCAL_HOST=http://langfuse:3000`

The checked-in template intentionally cannot launch production without installer
resolution or an explicit pinned tag.
When you run the installer from a Git checkout, Stage 2 rewrites those image tags to the matching published release tag or `sha-<shortsha>` for that checkout unless you pass `--image-tag`.
Tagged releases publish a pinned `env.standalone-vX.Y.Z` companion asset so standalone installs can consume exact versioned image tags without editing the template by hand.

## Rerank provider selection

Standalone reranking is controlled by the same runtime sources used in local
development:

- `config/connections.yaml` decides when the `reranker` service is actually
  required.
- `scripts/install/lib/templates/env.standalone` is the operator-facing env
  baseline.
- `docker-compose.production.yml` carries the backend env wiring plus the
  optional `local-reranker` Compose profile.

The relevant env keys are:

- `RERANK_PROVIDER`
- `BEDROCK_RERANK_MODEL_ARN`
- `RERANKER_URL`

Current modes:

`RERANK_PROVIDER` must be set to one of the modes below. Blank values are
invalid and cause reranked searches plus the reranker health check to fail.

- `RERANK_PROVIDER=gemini_decisions`
  Reranks and relevance-filters retrieved passages using Google Gemini Decision 2
  via the direct REST API (`GEMINI_API_KEY` required; optional `GEMINI_RERANK_*`
  tuning limits under `.env.example`). Calls respect the active paper-run
  deadline and count reported usage toward its USD limit, even when Gemini
  returns malformed answers. Include provider `gemini` and model
  `gemini-decision-2` in the reviewed pricing snapshot. If the snapshot cannot
  price reported nonzero usage, the budget alerts once per paper and continues
  without adding that cost.
- `RERANK_PROVIDER=bedrock_cohere`
  This remains the standalone template default because `env.standalone` sets it.
  Existing Bedrock-backed installs do not need to re-opt in.
- `RERANK_PROVIDER=local_transformers`
  Use this only when you will also run the optional `local-reranker` Compose
  profile so the backend can reach `RERANKER_URL`.
- `RERANK_PROVIDER=none`
  Disables backend post-retrieval reranking and preserves retrieval order.

Important behavior:

- Reranking happens in the backend after retrieval. This is not a primary
  Weaviate query-time rerank workflow.
- The local reranker service is required only for `local_transformers`. The
  `reranker` connection stays optional for `gemini_decisions`, `bedrock_cohere`,
  and `none`.
- `RERANKER_URL` may stay on its default internal Compose hostname unless you
  intentionally point the backend at a different local reranker service.

For operator validation steps, use
[`docs/deployment/rerank-provider-smoke-test-matrix.md`](rerank-provider-smoke-test-matrix.md).

## Optional Alliance curation database integration

`curation_db` is optional in standalone deployment and is not part of the
generic third-party install path.

- If you do nothing, the standalone stack should still install and run normally
  with `curation_db` treated as `not_configured`
- The default standalone installer does not prompt for `CURATION_DB_*` values
- This integration is mainly for deployments that want direct SQL access to an
  AGR curation PostgreSQL database for extra lookup/tooling features

Treat it as a post-install add-on rather than a base requirement.

To add it later, set either:

- `CURATION_DB_URL=postgresql://...`
- or `CURATION_DB_CREDENTIALS_SOURCE=aws_secrets` plus the relevant
  `CURATION_DB_AWS_SECRET_ID`, `AWS_PROFILE`, and `AWS_REGION`

Then rerun the guarded production start-and-verify stage. Compose only recreates
services whose effective configuration changed:

```bash
scripts/install/install.sh --from-stage 6
```

On a generic third-party install, `/health` should not be degraded just because
`curation_db` is unset.

## PDF extraction service

The PDF extraction service (`agr_pdf_extraction_service`) runs in its own
Docker Compose stack, separate from the main AI Curation stack.  Because
the backend runs inside a Docker container, service URLs that use
`localhost` will not work — `localhost` inside a container refers to the
container itself, not the host machine.

The installer (Stage 5) writes the correct URL automatically:

```
PDF_EXTRACTION_SERVICE_URL=http://host.docker.internal:<port>
```

`host.docker.internal` resolves to the host machine from inside any
container because the production Compose file includes:

```yaml
extra_hosts:
  - "host.docker.internal:host-gateway"
```

If you configured the PDF extraction URL manually or are upgrading from an
older install, verify that `~/.agr_ai_curation/.env` uses
`host.docker.internal` rather than `localhost`:

```bash
# Wrong — unreachable from inside the backend container
PDF_EXTRACTION_SERVICE_URL=http://localhost:5000

# Correct
PDF_EXTRACTION_SERVICE_URL=http://host.docker.internal:5000
```

After changing the URL, rerun the guarded production start-and-verify stage:

```bash
scripts/install/install.sh --from-stage 6
```

## Authentication (OIDC)

OIDC authentication is implemented and supported for independent deployments.
Use your provider's OIDC configuration values in environment variables and runtime config.

## Group Mapping Configuration

Group mapping uses `provider_groups` in `config/groups.yaml`.
Each entry must match a group name in the identity provider's group claim
exactly (matching is case-sensitive); unlisted provider groups map to no group.

Example:

```yaml
groups:
  MGI:
    name: MGI Curators
    provider_groups:
      - mgi-curators
      - mgi-admins
```

`cognito_groups` is legacy terminology and should not be used in new configuration examples.

## Shared authentication for TraceReview

The backend and TraceReview install `backend/auth_runtime`, which owns the
provider-neutral principal contract, provider factory, OIDC/Cognito token
validation, PKCE, and session cookies. Both use `AUTH_PROVIDER` and the same
`OIDC_*` settings. Set `OIDC_GROUP_CLAIM` explicitly for your provider (including
dot paths such as `realm_access.roles`). Cognito uses the same OIDC implementation;
Alliance Cognito defaults live in deployment configuration rather than the runtime.

Register a separate TraceReview callback with your identity provider. In the main
Compose stack, set `TRACE_REVIEW_OIDC_REDIRECT_URI` (or
`TRACE_REVIEW_COGNITO_REDIRECT_URI`) to the TraceReview frontend origin followed
by `/api/auth/callback`. Standalone TraceReview uses `OIDC_REDIRECT_URI` or
`COGNITO_REDIRECT_URI` directly. Production disables development auth in both
services. Configuration errors do not enable a development bypass.

Deploy both service images together: internal requests now use only
`X-Trusted-Caller-Sub` and `X-Trusted-Caller-Email`, authenticated by
`TRACE_REVIEW_INTERNAL_API_TOKEN`. The AGR-branded headers from ALL-908 were
removed because core service auth is project-neutral. Old headers and the legacy
`cognito_token` browser cookie are no longer accepted; existing users with only
that cookie must log in again. Feedback artifact owner/admin authorization still
runs in the main backend after the trusted identity is forwarded.
