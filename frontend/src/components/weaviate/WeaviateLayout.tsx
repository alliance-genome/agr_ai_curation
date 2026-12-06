import React from 'react'
import { Link as RouterLink, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { Box, Button, Stack, Typography, alpha } from '@mui/material'
import type { Theme } from '@mui/material/styles'
import { Add as AddIcon, Description as DescriptionIcon } from '@mui/icons-material'

function isDocumentsSubrouteActive(pathname: string, targetPath: string): boolean {
  const normalizedPathname = pathname.replace(/\/+$/, '') || '/'
  if (targetPath === '/weaviate/documents') {
    return (
      normalizedPathname === '/weaviate'
      || normalizedPathname === '/weaviate/documents'
      || normalizedPathname.startsWith('/weaviate/documents/')
    )
  }
  return (
    normalizedPathname === targetPath
    || normalizedPathname.startsWith(`${targetPath}/`)
  )
}

const WeaviateLayout: React.FC = () => {
  const location = useLocation()
  const navigate = useNavigate()

  const isLibraryActive = isDocumentsSubrouteActive(location.pathname, '/weaviate/documents')
  const isAddLiteratureActive = isDocumentsSubrouteActive(
    location.pathname,
    '/weaviate/add-literature',
  )

  const getSegmentSx = (isActive: boolean) => (theme: Theme) => ({
    minHeight: 30,
    height: 30,
    px: 1.25,
    borderRadius: '6px',
    fontSize: '0.8125rem',
    fontWeight: isActive ? 600 : 500,
    lineHeight: 1.2,
    whiteSpace: 'nowrap' as const,
    textDecoration: 'none',
    border: '1px solid',
    borderColor: isActive ? alpha(theme.palette.primary.main, 0.35) : 'transparent',
    bgcolor: isActive
      ? alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.18 : 0.12)
      : 'transparent',
    color: isActive
      ? theme.palette.mode === 'dark'
        ? theme.palette.primary.light
        : theme.palette.primary.dark
      : theme.palette.text.secondary,
    '&:hover': {
      bgcolor: isActive
        ? alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.24 : 0.16)
        : theme.palette.action.hover,
      color: isActive
        ? theme.palette.mode === 'dark'
          ? theme.palette.primary.light
          : theme.palette.primary.dark
        : theme.palette.text.primary,
    },
  })

  return (
    <Box
      sx={{
        display: 'flex',
        flexDirection: 'column',
        width: '100%',
        height: '100%',
        minHeight: 0,
        overflow: 'hidden',
      }}
    >
      <Box
        component="header"
        data-testid="documents-workspace-header"
        sx={{
          minHeight: 54,
          px: { xs: 2, sm: 3 },
          py: 1,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 1.5,
          flexWrap: 'wrap',
          flexShrink: 0,
          borderBottom: 1,
          borderColor: 'divider',
          bgcolor: 'background.paper',
        }}
      >
        <Stack direction="row" spacing={2} useFlexGap sx={{ alignItems: 'center', flexWrap: 'wrap' }}>
          <Typography
            variant="h6"
            component="h1"
            sx={{
              fontWeight: 700,
              fontSize: '1.0625rem',
              lineHeight: 1.2,
              letterSpacing: '-0.01em',
            }}
          >
            Documents
          </Typography>

          <Box
            component="nav"
            aria-label="Documents navigation"
            sx={(theme) => ({
              display: 'inline-flex',
              alignItems: 'center',
              gap: 0.25,
              p: 0.375,
              borderRadius: '8px',
              border: 1,
              borderColor: 'divider',
              bgcolor: theme.palette.mode === 'dark'
                ? alpha(theme.palette.common.white, 0.04)
                : alpha(theme.palette.text.primary, 0.04),
            })}
          >
            <Button
              component={RouterLink}
              to="/weaviate/documents"
              size="small"
              startIcon={<DescriptionIcon sx={{ fontSize: 16 }} />}
              aria-current={isLibraryActive ? 'page' : undefined}
              sx={getSegmentSx(isLibraryActive)}
            >
              Library
            </Button>
            <Button
              component={RouterLink}
              to="/weaviate/add-literature"
              size="small"
              startIcon={<AddIcon sx={{ fontSize: 16 }} />}
              aria-current={isAddLiteratureActive ? 'page' : undefined}
              sx={getSegmentSx(isAddLiteratureActive)}
            >
              Add Literature
            </Button>
          </Box>
        </Stack>

        {isAddLiteratureActive ? (
          <Typography
            variant="caption"
            sx={{
              color: 'text.secondary',
              fontSize: '0.75rem',
            }}
          >
            Paste identifiers or drop PDFs to add papers to your Library
          </Typography>
        ) : (
          <Button
            variant="contained"
            size="small"
            startIcon={<AddIcon sx={{ fontSize: 16 }} />}
            onClick={() => navigate('/weaviate/add-literature')}
          >
            Add Literature
          </Button>
        )}
      </Box>

      <Box
        component="main"
        sx={{
          flex: '1 1 auto',
          width: '100%',
          height: '100%',
          minWidth: 0,
          minHeight: 0,
          marginLeft: 0,
          px: { xs: 2, sm: 3 },
          py: { xs: 1.5, sm: 2 },
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'stretch',
          overflow: 'hidden',
        }}
      >
        <Box
          data-testid="weaviate-outlet-frame"
          sx={{
            width: '100%',
            maxWidth: 'none',
            flex: '1 1 auto',
            minHeight: 0,
            display: 'flex',
            flexDirection: 'column',
            overflow: 'hidden',
          }}
        >
          <Outlet />
        </Box>
      </Box>
    </Box>
  )
}

export default WeaviateLayout
