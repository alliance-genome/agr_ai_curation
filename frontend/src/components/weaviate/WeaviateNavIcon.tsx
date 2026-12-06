import React from 'react';
import { Box, Typography } from '@mui/material';
import { Storage } from '@mui/icons-material';
import { useLocation, useNavigate } from 'react-router-dom';

import { getAppBarNavItemSx, isAppBarRouteActive } from '../common/buttonStyles';

const WeaviateNavIcon: React.FC = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const isActive = isAppBarRouteActive(location.pathname, '/weaviate');

  const handleClick = () => {
    navigate('/weaviate');
  };

  return (
    <Box
      role="button"
      tabIndex={0}
      aria-label="Documents"
      aria-current={isActive ? 'page' : undefined}
      onKeyDown={(e) => e.key === 'Enter' && handleClick()}
      sx={getAppBarNavItemSx(isActive)}
      onClick={handleClick}
    >
      <Storage fontSize="small" />
      <Typography variant="body2">Documents</Typography>
    </Box>
  );
};

export default WeaviateNavIcon;