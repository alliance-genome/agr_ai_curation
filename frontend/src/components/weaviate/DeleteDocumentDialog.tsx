import React, { useId, useRef } from 'react';
import {
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
} from '@mui/material';
import type { DocumentSummary } from '../../services/weaviate';

export const DELETE_PAPER_DIALOG_TITLE = 'Delete this paper?';
export const DELETE_PAPER_CANCEL_LABEL = 'Cancel';
export const DELETE_PAPER_CONFIRM_LABEL = 'Delete paper';
export const DELETE_PAPER_DELETING_LABEL = 'Deleting\u2026';

export function getPaperDisplayName(
  document: Pick<DocumentSummary, 'title' | 'filename'> | null | undefined,
): string {
  const trimmedTitle = document?.title?.trim();
  if (trimmedTitle) {
    return trimmedTitle;
  }
  const trimmedFilename = document?.filename?.trim();
  if (trimmedFilename) {
    return trimmedFilename;
  }
  return '';
}

export function formatDeletePaperBody(paperName: string): string {
  return `"${paperName}" and any added supplements or review sessions for it will be permanently deleted from your Library. This cannot be undone.`;
}

export interface DeleteDocumentDialogProps {
  open: boolean;
  paperName: string;
  deleting: boolean;
  confirmDisabled?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}

const DeleteDocumentDialog: React.FC<DeleteDocumentDialogProps> = ({
  open,
  paperName,
  deleting,
  confirmDisabled = false,
  onCancel,
  onConfirm,
}) => {
  const titleId = useId();
  const descriptionId = useId();
  const lastPaperNameRef = useRef(paperName);

  if (paperName) {
    lastPaperNameRef.current = paperName;
  }

  const displayPaperName = open ? paperName : (paperName || lastPaperNameRef.current);
  const cancelDisabled = !open || deleting;
  const isConfirmDisabled = !open || deleting || confirmDisabled;

  const handleClose = React.useCallback(() => {
    if (!open || deleting) {
      return;
    }
    onCancel();
  }, [deleting, onCancel, open]);

  const handleConfirm = React.useCallback(() => {
    if (!open || deleting || confirmDisabled) {
      return;
    }
    onConfirm();
  }, [confirmDisabled, deleting, onConfirm, open]);

  return (
    <Dialog
      open={open}
      onClose={deleting ? undefined : handleClose}
      aria-labelledby={titleId}
      aria-describedby={descriptionId}
      maxWidth="xs"
      fullWidth
    >
      <DialogTitle id={titleId}>{DELETE_PAPER_DIALOG_TITLE}</DialogTitle>
      <DialogContent>
        <DialogContentText id={descriptionId} sx={{ color: 'text.secondary' }}>
          {formatDeletePaperBody(displayPaperName)}
        </DialogContentText>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button onClick={handleClose} disabled={cancelDisabled} autoFocus>
          {DELETE_PAPER_CANCEL_LABEL}
        </Button>
        <Button
          onClick={handleConfirm}
          color="error"
          variant="contained"
          disabled={isConfirmDisabled}
        >
          {deleting ? DELETE_PAPER_DELETING_LABEL : DELETE_PAPER_CONFIRM_LABEL}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

export default DeleteDocumentDialog;
