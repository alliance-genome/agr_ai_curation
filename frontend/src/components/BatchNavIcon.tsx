import React, { useContext } from 'react';
import { Box, Typography, Badge } from '@mui/material';
import { Inventory2 as BatchIcon } from '@mui/icons-material';
import { useLocation, useNavigate } from 'react-router-dom';

import { getAppBarNavItemSx, isAppBarRouteActive } from './common/buttonStyles';
import { BatchCountsContext } from '../features/notifications/useGlobalPolling';

const BatchNavIcon: React.FC = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const status = useContext(BatchCountsContext);
  const pendingDocuments = status === null ? 0 : status.pending_documents;
  const isActive = isAppBarRouteActive(location.pathname, '/batch');

  const handleClick = () => {
    navigate('/batch');
  };

  return (
    <Box
      // CR-12: Add accessibility attributes
      role="button"
      tabIndex={0}
      aria-label={`Batch processing${pendingDocuments > 0 ? `, ${pendingDocuments} document${pendingDocuments === 1 ? '' : 's'} remaining` : ''}`}
      aria-current={isActive ? 'page' : undefined}
      onKeyDown={(e) => e.key === 'Enter' && handleClick()}
      sx={getAppBarNavItemSx(isActive)}
      onClick={handleClick}
    >
      <Badge
        badgeContent={pendingDocuments}
        color="warning"
        invisible={pendingDocuments === 0}
        sx={{
          '& .MuiBadge-badge': {
            fontSize: '0.65rem',
            height: 16,
            minWidth: 16,
          },
        }}
      >
        <BatchIcon fontSize="small" />
      </Badge>
      <Typography variant="body2">Batch</Typography>
    </Box>
  );
};

export default BatchNavIcon;
