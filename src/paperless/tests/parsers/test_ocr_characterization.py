"""Characterize OCR archive and error behavior for representative inputs."""

from pathlib import Path

import pikepdf
import pytest
from ocrmypdf import SubprocessOutputError
from PIL import UnidentifiedImageError

from documents.parsers import ParseError
from paperless.models import ModeChoices
from paperless.parsers.tesseract import RasterisedDocumentParser


@pytest.mark.parametrize(
    ("sample", "mime_type", "expected_pages"),
    [
        ("simple.png", "image/png", 1),
        ("multi-page-images.pdf", "application/pdf", 3),
    ],
)
def test_archive_preserves_page_count(
    tesseract_parser: RasterisedDocumentParser,
    tesseract_samples_dir: Path,
    sample: str,
    mime_type: str,
    expected_pages: int,
) -> None:
    tesseract_parser.settings.mode = ModeChoices.AUTO
    tesseract_parser.parse(tesseract_samples_dir / sample, mime_type)

    archive = tesseract_parser.get_archive_path()
    assert archive is not None
    with pikepdf.open(archive) as pdf:
        assert len(pdf.pages) == expected_pages


def test_blank_image_returns_empty_text_and_archive(
    tesseract_parser: RasterisedDocumentParser,
    tesseract_samples_dir: Path,
) -> None:
    tesseract_parser.settings.mode = ModeChoices.AUTO
    tesseract_parser.parse(tesseract_samples_dir / "no-text-alpha.png", "image/png")

    assert tesseract_parser.get_text() == ""
    archive = tesseract_parser.get_archive_path()
    assert archive is not None
    assert archive.read_bytes().startswith(b"%PDF-")


def test_corrupt_image_raises_unidentified_image_error(
    tesseract_parser: RasterisedDocumentParser,
    tmp_path: Path,
) -> None:
    tesseract_parser.settings.mode = ModeChoices.AUTO
    corrupt_image = tmp_path / "corrupt.png"
    corrupt_image.write_bytes(b"not a PNG image")

    # Argument construction opens the image before parser error translation.
    with pytest.raises(UnidentifiedImageError):
        tesseract_parser.parse(corrupt_image, "image/png")


def test_image_engine_failure_is_reported_as_parse_error(
    tesseract_parser: RasterisedDocumentParser,
    tesseract_samples_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tesseract_parser.settings.mode = ModeChoices.AUTO
    failure = SubprocessOutputError("OCR engine failed")

    def fail_ocr(**kwargs: object) -> None:
        raise failure

    monkeypatch.setattr("ocrmypdf.ocr", fail_ocr)
    with pytest.raises(ParseError, match="OCR engine failed") as exc_info:
        tesseract_parser.parse(tesseract_samples_dir / "simple.png", "image/png")

    assert exc_info.value.__cause__ is failure
