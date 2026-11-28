from pathlib import Path
from unittest.mock import Mock

import pytest

from documents import tasks
from documents.models import Document
from documents.tests.utils import paperless_environment

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def continuation(monkeypatch):
    with paperless_environment() as directories:
        source = directories.originals_dir / "source.pdf"
        source.write_bytes(b"synthetic original, never parsed")
        archive = directories.scratch_dir / "working.pdf"
        archive.write_bytes(b"synthetic replacement archive")
        thumbnail = directories.scratch_dir / "working.webp"
        thumbnail.write_bytes(b"synthetic replacement thumbnail")
        document = Document.objects.create(
            title="I7 synthetic continuation characterization",
            content="old content",
            mime_type="application/pdf",
            filename=str(source),
            checksum="old-original-checksum",
            archive_filename="old.pdf",
            archive_checksum="old-archive-checksum",
        )
        document.archive_path.write_bytes(b"old archive")
        document.thumbnail_path.write_bytes(b"old thumbnail")
        parser = Mock()
        parser.get_text.return_value = "new content"
        parser.get_archive_path.return_value = archive
        parser.get_thumbnail.return_value = thumbnail
        monkeypatch.setattr(
            "documents.ocr_thumbnail.make_remote_thumbnail",
            parser.get_thumbnail,
        )
        parser_class = Mock()
        parser_class.return_value.__enter__ = Mock(return_value=parser)
        parser_class.return_value.__exit__ = Mock(return_value=False)
        registry = Mock()
        registry.get_parser_for_file.return_value = parser_class
        monkeypatch.setattr(tasks, "get_parser_registry", lambda: registry)
        monkeypatch.setattr(tasks, "should_produce_archive", lambda *args: True)
        filename = Mock(return_value="new.pdf")
        monkeypatch.setattr(tasks, "generate_unique_filename", filename)
        backend = Mock()
        monkeypatch.setattr("documents.search.get_backend", lambda: backend)
        cache = Mock()
        monkeypatch.setattr(tasks, "clear_document_caches", cache)
        monkeypatch.setattr(tasks, "AIConfig", lambda: Mock(llm_index_enabled=False))
        log = Mock()
        monkeypatch.setattr(tasks, "logger", log)
        yield document, parser, archive, thumbnail, backend, cache, log


def test_original_continuation_commits_files_text_then_index_and_cache(continuation):
    document, parser, archive, thumbnail, backend, cache, log = continuation
    assert tasks.update_document_content_maybe_archive_file(document.pk) is None
    document.refresh_from_db()
    assert document.content == "new content"
    assert document.archive_checksum == tasks.compute_checksum(document.archive_path)
    assert document.archive_path.read_bytes() == b"synthetic replacement archive"
    assert document.thumbnail_path.read_bytes() == b"synthetic replacement thumbnail"
    assert document.source_path.read_bytes() == b"synthetic original, never parsed"
    assert not archive.exists()
    assert not thumbnail.exists()
    backend.add_or_update.assert_called_once()
    cache.assert_called_once_with(document.pk)
    log.exception.assert_not_called()
    parser.parse.assert_called_once()


@pytest.mark.parametrize("failure", ["parse", "get_thumbnail"])
def test_preparation_failure_returns_normally_without_canonical_effects(
    continuation,
    failure,
):
    document, parser, _, _, backend, cache, log = continuation
    getattr(parser, failure).side_effect = OSError("synthetic preparation fault")
    assert tasks.update_document_content_maybe_archive_file(document.pk) is None
    document.refresh_from_db()
    assert document.content == "old content"
    assert document.archive_path.read_bytes() == b"old archive"
    assert document.thumbnail_path.read_bytes() == b"old thumbnail"
    backend.add_or_update.assert_not_called()
    cache.assert_not_called()
    log.exception.assert_called_once()


@pytest.mark.parametrize("failed_move", [1, 2])
def test_file_move_failure_rolls_back_database_without_rolling_back_prior_moves(
    continuation,
    monkeypatch,
    failed_move,
):
    document, _, archive, thumbnail, backend, cache, log = continuation
    move = tasks.shutil.move
    moves = []

    def move_with_fault(source, destination):
        moves.append((Path(source), Path(destination)))
        if len(moves) == failed_move:
            raise OSError("synthetic move fault")
        return move(source, destination)

    monkeypatch.setattr(tasks.shutil, "move", move_with_fault)
    assert tasks.update_document_content_maybe_archive_file(document.pk) is None
    document.refresh_from_db()
    assert document.content == "old content"
    assert document.archive_filename == "old.pdf"
    assert document.archive_checksum == "old-archive-checksum"
    assert document.archive_path.read_bytes() == b"old archive"
    assert document.thumbnail_path.read_bytes() == b"old thumbnail"
    assert len(moves) == failed_move
    if failed_move == 2:
        assert moves[0][1].read_bytes() == b"synthetic replacement archive"
        assert not archive.exists()
    else:
        assert archive.exists()
        assert not moves[0][1].exists()
    assert thumbnail.exists()
    backend.add_or_update.assert_not_called()
    cache.assert_not_called()
    log.exception.assert_called_once()


@pytest.mark.parametrize("failure", ["index", "cache"])
def test_downstream_failure_returns_normally_after_canonical_commit(
    continuation,
    failure,
):
    document, _, _, _, backend, cache, log = continuation
    failing_call = backend.add_or_update if failure == "index" else cache
    failing_call.side_effect = OSError("synthetic downstream fault")
    assert tasks.update_document_content_maybe_archive_file(document.pk) is None
    document.refresh_from_db()
    assert document.content == "new content"
    assert document.archive_checksum == tasks.compute_checksum(document.archive_path)
    assert document.archive_path.read_bytes() == b"synthetic replacement archive"
    assert document.thumbnail_path.read_bytes() == b"synthetic replacement thumbnail"
    backend.add_or_update.assert_called_once()
    if failure == "index":
        cache.assert_not_called()
    else:
        cache.assert_called_once_with(document.pk)
    log.exception.assert_called_once()


def test_parser_configuration_failure_propagates_before_guarded_continuation(
    continuation,
):
    document, parser, _, _, backend, cache, log = continuation
    parser.configure.side_effect = ValueError("synthetic configuration fault")
    with pytest.raises(ValueError, match="synthetic configuration fault"):
        tasks.update_document_content_maybe_archive_file(document.pk)
    document.refresh_from_db()
    assert document.content == "old content"
    backend.add_or_update.assert_not_called()
    cache.assert_not_called()
    log.exception.assert_not_called()
