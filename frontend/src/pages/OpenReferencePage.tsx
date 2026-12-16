import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Link as RouterLink, useLocation, useNavigate } from 'react-router-dom';
import { Alert, Box, Button, CircularProgress, Stack, Typography } from '@mui/material';

import {
  buildAddLiteratureReferenceUrl,
  parseReferenceQueryParams,
} from '@/features/documents/referenceDeepLinks';
import { useLoadDocumentForChat } from '@/features/documents/useLoadDocumentForChat';
import { AuthenticationError, lookupDocumentByReference } from '@/services/weaviate';

const isAbortError = (error: unknown): boolean => (
  typeof error === 'object' && error !== null && 'name' in error && error.name === 'AbortError'
);

/**
 * Deep-link entry point (`/open?reference=...`) for external literature systems
 * such as ABC search results.
 *
 * - 0 references -> `/weaviate/add-literature`
 * - 1 reference -> lightweight DB-first lookup in the current curator's library;
 *   if already ready, opens directly in Chat (`/`). If confirmed absent
 *   (`found === false`), routes to `/weaviate/add-literature?reference=...`.
 *   If lookup fails or returns an incomplete record, surfaces a retryable error
 *   with a manual link to Add Literature rather than masking the error.
 * - 2+ references -> routes directly to `/weaviate/add-literature?reference=...`
 *   for batch-limited auto-resolve & import.
 */
const OpenReferencePage: React.FC = () => {
  const location = useLocation();
  const navigate = useNavigate();
  const loadDocumentForChat = useLoadDocumentForChat();
  const [lookupError, setLookupError] = useState<string | null>(null);
  const [retryAttempt, setRetryAttempt] = useState(0);
  const references = useMemo(
    () => parseReferenceQueryParams(location.search),
    [location.search],
  );

  const handleRetry = useCallback(() => {
    setLookupError(null);
    setRetryAttempt((previous) => previous + 1);
  }, []);

  useEffect(() => {
    setLookupError(null);

    if (references.length === 0) {
      navigate('/weaviate/add-literature', { replace: true });
      return;
    }

    if (references.length > 1) {
      navigate(buildAddLiteratureReferenceUrl(references), { replace: true });
      return;
    }

    const singleReference = references[0];
    const controller = new AbortController();
    let active = true;

    void lookupDocumentByReference(singleReference, { signal: controller.signal })
      .then((result) => {
        if (!active || controller.signal.aborted) {
          return;
        }
        if (result.found) {
          if (result.documentId) {
            loadDocumentForChat(
              {
                id: result.documentId,
                filename: result.filename,
              },
              { replace: true },
            );
            return;
          }
          setLookupError(
            `Library lookup matched ${singleReference} but returned an incomplete document record. Try again or continue to Add Literature.`,
          );
          return;
        }
        navigate(buildAddLiteratureReferenceUrl([singleReference]), { replace: true });
      })
      .catch((error) => {
        if (!active || controller.signal.aborted || isAbortError(error)) {
          return;
        }
        if (error instanceof AuthenticationError) {
          return;
        }
        const message = error instanceof Error && error.message.trim()
          ? error.message.trim()
          : `Could not check your library for ${singleReference}.`;
        setLookupError(message);
      });

    return () => {
      active = false;
      controller.abort();
    };
  }, [loadDocumentForChat, navigate, references, retryAttempt]);

  const singleReferenceLabel = references.length === 1 ? references[0] : null;

  return (
    <Box
      data-testid="open-reference-page"
      sx={{
        flex: 1,
        display: 'flex',
        justifyContent: 'center',
        alignItems: 'center',
        minHeight: 240,
        p: 3,
      }}
    >
      {lookupError && singleReferenceLabel ? (
        <Stack spacing={2} sx={{ alignItems: 'center', maxWidth: 520, width: '100%' }}>
          <Alert severity="error" sx={{ width: '100%' }}>
            {lookupError}
          </Alert>
          <Stack direction="row" spacing={1.5}>
            <Button variant="contained" size="small" onClick={handleRetry}>
              Try again
            </Button>
            <Button
              variant="outlined"
              size="small"
              component={RouterLink}
              to={buildAddLiteratureReferenceUrl([singleReferenceLabel])}
            >
              Continue to Add Literature
            </Button>
          </Stack>
        </Stack>
      ) : (
        <Stack spacing={2} sx={{ alignItems: 'center', textAlign: 'center' }}>
          <CircularProgress size={32} />
          <Typography variant="body2" color="text.secondary">
            {singleReferenceLabel
              ? `Checking your library for ${singleReferenceLabel}…`
              : 'Opening Add Literature…'}
          </Typography>
        </Stack>
      )}
    </Box>
  );
};

export default OpenReferencePage;
