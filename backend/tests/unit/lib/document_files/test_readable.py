"""The readable-files value every document read takes (KANBAN-1976 / ALL-1460, P8a)."""

import asyncio

import pytest

from src.lib.document_files.readable import (
    ReadableFile,
    ReadableFiles,
    ReadingScope,
    current_reading_scope,
    reading_scope,
)
from tests.readable_files_support import files


PAPER = files("doc-1", ("paper.pdf", 0, 41), ("Table S1.xlsx", 42, 60), ("Data S2.docx", 70, 75))


@pytest.mark.parametrize("index, name", [
    (0, "paper.pdf"), (41, "paper.pdf"), (42, "Table S1.xlsx"), (60, "Table S1.xlsx"),
    (70, "Data S2.docx"), (75, "Data S2.docx"),
])
def test_a_piece_number_belongs_to_the_file_whose_range_holds_it(index, name):
    assert PAPER.contains(index)
    assert PAPER.file_for(index).display_name == name


@pytest.mark.parametrize("index", [-1, 61, 69, 76, True, "3", 4.0, None])
def test_a_piece_number_outside_every_range_or_not_an_integer_is_not_readable(index):
    assert not PAPER.contains(index)
    assert PAPER.file_for(index) is None


def test_the_ranges_read_as_today_for_one_file_and_name_each_file_for_several():
    one = ReadableFiles("doc-1", (ReadableFile("f", "paper.pdf", "main", 0, 348, "PDF", "paper.pdf", True, None, None),))

    assert one.ranges_text() == "0 to 348"
    assert PAPER.ranges_text() == "0 to 41 (paper.pdf), 42 to 60 (Table S1.xlsx), 70 to 75 (Data S2.docx)"


def test_ranges_are_told_in_piece_order_whatever_the_tab_order():
    reordered = ReadableFiles("doc-1", (
        ReadableFile("b", "Table S1.xlsx", "supplement", 42, 60, "Excel", "Table S1.xlsx", False, "artifact-b", "b" * 64),
        ReadableFile("a", "paper.pdf", "main", 0, 41, "PDF", "paper.pdf", True, None, None),
    ))

    assert reordered.ranges_text() == "0 to 41 (paper.pdf), 42 to 60 (Table S1.xlsx)"


def test_the_fingerprint_changes_when_a_file_is_added_or_removed():
    fewer = files("doc-1", ("paper.pdf", 0, 41), ("Table S1.xlsx", 42, 60))

    assert PAPER.fingerprint != fewer.fingerprint
    assert files("doc-1", ("paper.pdf", 0, 41), ("Table S1.xlsx", 42, 60)).fingerprint == fewer.fingerprint


def test_runs_read_every_ready_file_unless_their_scope_says_main_file_only():
    assert current_reading_scope() is ReadingScope.ALL_READY_FILES
    with reading_scope(ReadingScope.MAIN_FILE_ONLY):
        assert current_reading_scope() is ReadingScope.MAIN_FILE_ONLY
    assert current_reading_scope() is ReadingScope.ALL_READY_FILES
    with pytest.raises(TypeError):
        with reading_scope("main_file_only"):
            pass


def test_the_scope_reaches_tasks_and_threads_started_inside_it():
    async def read():
        return current_reading_scope()

    async def inside():
        thread_value = await asyncio.to_thread(current_reading_scope)
        task_value = await asyncio.create_task(read())
        return thread_value, task_value

    with reading_scope(ReadingScope.MAIN_FILE_ONLY):
        assert asyncio.run(inside()) == (ReadingScope.MAIN_FILE_ONLY, ReadingScope.MAIN_FILE_ONLY)


def test_files_sharing_a_name_get_numbered_labels_that_never_collide_with_a_real_name():
    from src.lib.document_files.readable import file_labels

    assert file_labels(["Table S1.xlsx", "Table S1.xlsx (2)", "Table S1.xlsx", "Table S1.xlsx"]) == [
        "Table S1.xlsx", "Table S1.xlsx (2)", "Table S1.xlsx (3)", "Table S1.xlsx (4)",
    ]
    readable = files("doc-1", ("Table S1.xlsx", 0, 1), ("Table S1.xlsx (2)", 2, 3), ("Table S1.xlsx", 4, 5))
    assert readable.by_label("Table S1.xlsx (2)").chunk_index_start == 2
    assert readable.by_label("Table S1.xlsx (3)").chunk_index_start == 4
    assert readable.by_label("Table S1.xlsx (5)") is None
    assert readable.ranges_text() == "0 to 1 (Table S1.xlsx), 2 to 3 (Table S1.xlsx (2)), 4 to 5 (Table S1.xlsx (3))"


def test_a_file_without_a_kind_or_label_cannot_be_built():
    with pytest.raises(TypeError):
        ReadableFile("f", "paper.pdf", "main", 0, 1)


def test_a_file_without_its_converted_artifact_cannot_be_built():
    # Read-time files-read entries take these from the file (ALL-1460); never defaulted.
    with pytest.raises(TypeError):
        ReadableFile("f", "paper.pdf", "main", 0, 1, "PDF", "paper.pdf", True)


def test_one_file_of_the_paper_can_be_read_on_its_own():
    sheet = PAPER.by_label("Table S1.xlsx")

    assert PAPER.only(sheet).files == (sheet,)
    with pytest.raises(Exception, match="not one of this paper's readable files"):
        PAPER.only(ReadableFile("x", "other.pdf", "supplement", 90, 99, "PDF", "other.pdf", True, "artifact-x", "9" * 64))


@pytest.mark.parametrize("display_mode, extension, kind", [
    ("local_pdf", None, "PDF"), ("provider_pdf_proxy", "pdf", "PDF"), ("text", "xlsx", "Excel"),
    ("text", "xls", "Excel"), ("text", ".DOCX", "Word"), ("text", "doc", "Word"), ("text", "csv", "CSV"),
    ("text", "txt", "text"), ("text", None, "text"),
])
def test_a_files_kind_comes_from_its_display_mode_and_extension(display_mode, extension, kind):
    from src.lib.document_files.readable import file_kind

    assert file_kind(display_mode, extension) == kind


@pytest.mark.parametrize("display_mode, source_markdown_path, trusted", [
    ("local_pdf", None, True),                                   # an upload read by the extraction service
    ("local_pdf", "sub/source_markdown/paper.md", False),        # a main paper imported from ABC's text
    ("provider_pdf_proxy", "sub/source_markdown/paper.md", False),
    ("text", "sub/source_markdown/sheet.md", False),             # a converted Word or Excel supplement
    ("text", None, False),                                       # a benchmark text paper
])
def test_only_a_file_the_extraction_service_read_from_its_pdf_has_real_pages(
    display_mode, source_markdown_path, trusted,
):
    # ALL-1460: decided from stored structure only; a stored page is never trusted otherwise.
    from src.lib.document_files.readable import file_pages_trusted

    assert file_pages_trusted(display_mode, source_markdown_path) is trusted
    file = ReadableFile("f", "paper.pdf", "main", 0, 9, "PDF", "paper.pdf", trusted, None, None)
    assert file.page_of(4) == (4 if trusted else None)


def test_explicit_selection_uses_canonical_ready_file_ids_and_suppresses_notices(paper_file_rows, monkeypatch):
    from uuid import uuid4

    from src.lib.document_files.readable import SelectedFilesScope, resolve_readable_files

    main, supplement, pending = paper_file_rows
    document_id = str(main.document_id)
    provider_id = str(uuid4())
    main.source_provider_source_file_id = provider_id
    monkeypatch.setattr("src.lib.pdf_jobs.service.supplement_wait_active", lambda *_: True)
    all_ready = resolve_readable_files(document_id, "owner")
    assert all_ready.files_being_added == 1 and all_ready.supplements_converting

    selection = SelectedFilesScope(document_id, frozenset({provider_id, str(supplement.id), str(pending.id)}))
    with reading_scope(selection):
        selected = resolve_readable_files(document_id, "owner")
    assert selected.files == (all_ready.files[1],)
    assert selected.files[0].label == "figures.pdf (2)"
    assert selected.files_being_added == 0 and not selected.supplements_converting
    assert current_reading_scope() is ReadingScope.ALL_READY_FILES

    for scope in (
        SelectedFilesScope(document_id, frozenset()),
        SelectedFilesScope(document_id, frozenset({str(pending.id), provider_id})),
        SelectedFilesScope(str(uuid4()), frozenset({str(main.id)})),
    ):
        with reading_scope(scope):
            empty = resolve_readable_files(document_id, "owner")
        assert empty.files == ()
        assert empty.files_being_added == 0 and not empty.supplements_converting
