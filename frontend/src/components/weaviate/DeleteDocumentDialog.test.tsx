import { describe, expect, it, vi } from 'vitest';
import userEvent from '@testing-library/user-event';
import { fireEvent, render, screen, within } from '../../test/test-utils';
import DeleteDocumentDialog, {
  DELETE_PAPER_CANCEL_LABEL,
  DELETE_PAPER_CONFIRM_LABEL,
  DELETE_PAPER_DELETING_LABEL,
  DELETE_PAPER_DIALOG_TITLE,
  formatDeletePaperBody,
  getPaperDisplayName,
} from './DeleteDocumentDialog';

describe('getPaperDisplayName', () => {
  it('prefers the trimmed display title when set and falls back to filename otherwise', () => {
    expect(getPaperDisplayName({ title: '  Gene Regulation Atlas  ', filename: 'atlas.pdf' })).toBe(
      'Gene Regulation Atlas',
    );
    expect(getPaperDisplayName({ title: null, filename: 'atlas.pdf' })).toBe('atlas.pdf');
    expect(getPaperDisplayName({ title: '   ', filename: 'atlas.pdf' })).toBe('atlas.pdf');
    expect(getPaperDisplayName({ title: undefined, filename: '  atlas.pdf  ' })).toBe('atlas.pdf');
    expect(getPaperDisplayName(null)).toBe('');
  });
});

describe('DeleteDocumentDialog', () => {
  it('renders the approved Option A wording with accessible title, description, and red contained confirm button', () => {
    render(
      <DeleteDocumentDialog
        open
        paperName="Gene Regulation Atlas"
        deleting={false}
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );

    const dialog = screen.getByRole('dialog', { name: DELETE_PAPER_DIALOG_TITLE });
    expect(dialog).toHaveAccessibleDescription(formatDeletePaperBody('Gene Regulation Atlas'));
    expect(
      within(dialog).getByText(
        '"Gene Regulation Atlas" and any added supplements or review sessions for it will be permanently deleted from your Library. This cannot be undone.',
      ),
    ).toBeInTheDocument();

    const cancelButton = within(dialog).getByRole('button', { name: DELETE_PAPER_CANCEL_LABEL });
    const confirmButton = within(dialog).getByRole('button', { name: DELETE_PAPER_CONFIRM_LABEL });
    expect(cancelButton).toHaveFocus();
    expect(confirmButton).toHaveClass('MuiButton-contained', 'MuiButton-colorError');
  });

  it('calls onCancel on Cancel, Escape, and backdrop click when idle, and never calls onConfirm', async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    const onConfirm = vi.fn();

    render(
      <DeleteDocumentDialog
        open
        paperName="atlas.pdf"
        deleting={false}
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    );

    const dialog = screen.getByRole('dialog', { name: DELETE_PAPER_DIALOG_TITLE });
    await user.click(within(dialog).getByRole('button', { name: DELETE_PAPER_CANCEL_LABEL }));
    expect(onCancel).toHaveBeenCalledTimes(1);

    await user.keyboard('{Escape}');
    expect(onCancel).toHaveBeenCalledTimes(2);

    const backdrop = document.querySelector('.MuiBackdrop-root') as HTMLElement | null;
    expect(backdrop).not.toBeNull();
    fireEvent.click(backdrop as HTMLElement);
    expect(onCancel).toHaveBeenCalledTimes(3);

    expect(onConfirm).not.toHaveBeenCalled();
  });

  it('locks buttons, Escape, and backdrop dismissal while deletion is in flight', async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    const onConfirm = vi.fn();

    render(
      <DeleteDocumentDialog
        open
        paperName="atlas.pdf"
        deleting
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    );

    const dialog = screen.getByRole('dialog', { name: DELETE_PAPER_DIALOG_TITLE });
    const cancelButton = within(dialog).getByRole('button', { name: DELETE_PAPER_CANCEL_LABEL });
    const confirmButton = within(dialog).getByRole('button', { name: DELETE_PAPER_DELETING_LABEL });

    expect(cancelButton).toBeDisabled();
    expect(confirmButton).toBeDisabled();
    expect(within(dialog).queryByRole('button', { name: DELETE_PAPER_CONFIRM_LABEL })).not.toBeInTheDocument();

    await user.keyboard('{Escape}');
    const backdrop = document.querySelector('.MuiBackdrop-root') as HTMLElement | null;
    expect(backdrop).not.toBeNull();
    fireEvent.click(backdrop as HTMLElement);

    expect(onCancel).not.toHaveBeenCalled();
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it('disables actions and ignores confirmation clicks as soon as open becomes false during exit transition', () => {
    const onCancel = vi.fn();
    const onConfirm = vi.fn();

    const { rerender } = render(
      <DeleteDocumentDialog
        open
        paperName="atlas.pdf"
        deleting={false}
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    );

    const dialog = screen.getByRole('dialog', { name: DELETE_PAPER_DIALOG_TITLE });
    const confirmButton = within(dialog).getByRole('button', { name: DELETE_PAPER_CONFIRM_LABEL });
    const cancelButton = within(dialog).getByRole('button', { name: DELETE_PAPER_CANCEL_LABEL });

    rerender(
      <DeleteDocumentDialog
        open={false}
        paperName="atlas.pdf"
        deleting={false}
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    );

    expect(confirmButton).toBeDisabled();
    expect(cancelButton).toBeDisabled();
    fireEvent.click(confirmButton);
    fireEvent.click(cancelButton);
    expect(onConfirm).not.toHaveBeenCalled();
    expect(onCancel).not.toHaveBeenCalled();
  });

  it('disables confirmation while keeping Cancel available when confirmDisabled is true', async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    const onConfirm = vi.fn();

    render(
      <DeleteDocumentDialog
        open
        paperName="atlas.pdf"
        deleting={false}
        confirmDisabled
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    );

    const dialog = screen.getByRole('dialog', { name: DELETE_PAPER_DIALOG_TITLE });
    const confirmButton = within(dialog).getByRole('button', { name: DELETE_PAPER_CONFIRM_LABEL });
    const cancelButton = within(dialog).getByRole('button', { name: DELETE_PAPER_CANCEL_LABEL });

    expect(confirmButton).toBeDisabled();
    expect(cancelButton).toBeEnabled();
    fireEvent.click(confirmButton);
    expect(onConfirm).not.toHaveBeenCalled();

    await user.click(cancelButton);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });
});
